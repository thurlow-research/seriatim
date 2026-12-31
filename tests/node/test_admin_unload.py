"""The traffic light and the unload worker (SPEC REQ-19a; TD-slice-4c §2.3, #133): AS23–AS28.

`AdminSwitch.run_unloader` runs against a fake Ollama on `httpx.MockTransport` (no socket)
and a virtual clock: its sleeps wait until a test moves the clock, so every step is
deterministic. The gate shares that clock, so its startup quarantine and drains move with it.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import anyio.lowlevel
import httpx
import pytest

from seriatim_node import admin as admin_module
from seriatim_node import state
from seriatim_node.admin import (
    BASELINE_TRIES,
    ESTIMATED,
    NO_BASELINE,
    NO_PROBE_FOUND,
    NO_RELEASE,
    NOT_CONFIRMED,
    OVER,
    UNATTRIBUTED,
    UNLOAD_CONFIRM_S,
    UNMEASURED,
    UNPLACED,
    AdminSwitch,
    Baseline,
    Light,
    gpu_allocated,
    gpu_baseline,
    gpu_held,
    gpu_recovered,
)
from seriatim_node.gate import Gate, Lease

POSIX = sys.platform != "win32"
DRAIN_S = 5.0
RECHECK_S = 30.0


class Time:
    """A virtual monotonic clock whose sleepers wake only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self._sleepers: list[tuple[float, anyio.Event]] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        wake = anyio.Event()
        self._sleepers.append((self.now + seconds, wake))
        await wake.wait()

    async def advance(self, seconds: float, *, step: float = 1.0) -> None:
        """Move the clock in steps, letting every task run after each."""
        end = self.now + seconds
        while True:
            await settle()
            if self.now >= end:
                return
            self.now = min(end, self.now + step)
            due = [s for s in self._sleepers if s[0] <= self.now]
            self._sleepers = [s for s in self._sleepers if s[0] > self.now]
            for _, wake in due:
                wake.set()


async def settle() -> None:
    for _ in range(50):
        await anyio.lowlevel.checkpoint()


class FakeOllama:
    """`/api/ps` and the unload: a model leaves `/api/ps` once unloaded, after `lag` more
    reads. An embedding model answers the `/api/generate` unload as the pinned build does
    (the PPE's capture, #306 F2): its empty-prompt `keep_alive: 0` request is handled before
    the completion check, so it unloads; a prompt would get a 400."""

    def __init__(self, *loaded: str) -> None:
        self.loaded = list(loaded)
        self.embedding: set[str] = set()
        self.stuck: set[str] = set()  # never leave `/api/ps`
        self.ps_status = 200
        self.generate_status = 200
        self.lag = 0
        self.failing: set[str] = set()  # their unload answers 500 (#306 F3)
        self.ps_body: bytes | None = None  # a 200 `/api/ps` answers this instead (#306 F1)
        self.on_ps: Callable[[], None] | None = None  # runs as `/api/ps` is read (#306 F5)
        self.hang: int | None = None  # from this `/api/ps` read on, never answer (#306 F5)
        self.release: anyio.Event | None = None  # set: the hung read answers then (#306 F11)
        self.requests: list[tuple[str, str, dict[str, object] | None]] = []
        self.vram: dict[str, object] = {}  # a model's `size_vram` (default 0; #310)
        self.rejecting: set[str] = set()  # their unload answers 404 (#342 F5)
        self.post_gate: anyio.Event | None = None  # set: unloads answer only once it is set
        self.held_posts = 0  # unloads held by `post_gate`
        self._leaving: dict[str, int] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.url.path == "/api/ps":
            if self.on_ps is not None:
                self.on_ps()
            if self.ps_status != 200:
                return httpx.Response(self.ps_status, json={"error": "boom"})
            for name, reads in list(self._leaving.items()):
                if reads <= 0:
                    del self._leaving[name]
                    if name in self.loaded:
                        self.loaded.remove(name)
                else:
                    self._leaving[name] = reads - 1
            if self.ps_body is not None:
                return httpx.Response(200, content=self.ps_body)
            return httpx.Response(200, json={"models": self.listing()})
        assert body is not None
        name = str(body["model"])
        if request.url.path == "/api/generate":
            if name in self.embedding and "prompt" in body:
                return httpx.Response(400, json={"error": "does not support generate"})
            if name in self.failing:
                return httpx.Response(500, json={"error": "boom"})
            if name in self.rejecting:
                return httpx.Response(404, json={"error": "not found"})
            if self.generate_status != 200:
                return httpx.Response(self.generate_status, json={"error": "boom"})
        if name not in self.stuck:
            self._leaving[name] = self.lag
        return httpx.Response(200, json={"done": True})

    async def ahandler(self, request: httpx.Request) -> httpx.Response:
        """The transport's handler: `hang` holds the `/api/ps` reads from that number on
        until the test ends, as a stalled Ollama does."""
        if self.post_gate is not None and request.method == "POST":
            self.held_posts += 1
            await self.post_gate.wait()
        reads = self.ps_reads() + (request.url.path == "/api/ps")
        if self.hang is not None and request.url.path == "/api/ps" and reads >= self.hang:
            self.requests.append((request.method, request.url.path, None))
            if self.release is not None:
                # Held past a cancel until released, as a response's shielded cleanup can be
                # (#306 F11).
                with anyio.CancelScope(shield=True):
                    await self.release.wait()
                self.hang = None
                return httpx.Response(200, json={"models": self.listing()})
            await anyio.Event().wait()
        return self.handler(request)

    def listing(self) -> list[dict[str, object]]:
        return [{"name": n, "size_vram": self.vram.get(n, 0)} for n in self.loaded]

    def unloads(self) -> list[tuple[str, dict[str, object] | None]]:
        return [(p, b) for m, p, b in self.requests if m == "POST"]

    def ps_reads(self) -> int:
        return sum(1 for m, p, _ in self.requests if (m, p) == ("GET", "/api/ps"))


MIB = 1 << 20


def device(
    used: int | None,
    basis: str = "free_plus_ollama",
    index: int = 0,
    free: int = 1000 * MIB,
    total: int = 24000 * MIB,
) -> dict:
    return {
        "index": index,
        "uuid": f"GPU-{index}",
        "basis": basis,
        "free_bytes": free,
        "total_bytes": total,
        "ollama_used_bytes": used,
    }


def nvidia(*devices: dict, **extra: object) -> dict:
    return {"source": "nvidia-smi", "devices": list(devices), **extra}


class FakeCapacity:
    """The sampler's `fresh()`: each call answers the next document (the last one repeats),
    or raises it if it is an exception; `ps_reads_at` records how many `/api/ps` reads came
    before each call, so a test sees the reading was taken after the empty one."""

    def __init__(self, ollama: FakeOllama, *docs: dict | Exception) -> None:
        self.ollama = ollama
        self.docs = list(docs)
        self.ps_reads_at: list[int] = []
        self.before: Callable[[], Awaitable[None]] | None = None  # runs inside each call

    async def fresh(self) -> dict:
        self.ps_reads_at.append(self.ollama.ps_reads())
        if self.before is not None:
            await self.before()
        doc = self.docs.pop(0) if len(self.docs) > 1 else self.docs[0]
        if isinstance(doc, Exception):
            raise doc
        return doc


@pytest.fixture
def sdir(tmp_path) -> Path:
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    if POSIX:
        os.chmod(d, 0o700)
    assert state.init_state(d, test_mode=True).outcome == "created"
    return d


class Rig:
    def __init__(self, sw: AdminSwitch, gate: Gate, time: Time, ollama: FakeOllama) -> None:
        self.sw = sw
        self.gate = gate
        self.time = time
        self.ollama = ollama

    def light(self) -> Light:
        return self.sw.light()


@asynccontextmanager
async def rig(
    sdir: Path,
    ollama: FakeOllama,
    *,
    quarantine_over: bool = True,
    capacity: FakeCapacity | None = None,
) -> AsyncIterator[Rig]:
    time = Time()
    gate = Gate(1, 1, DRAIN_S, 100, clock=time)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(ollama.ahandler), base_url="http://ollama"
    ) as client:
        sw = AdminSwitch(
            sdir,
            test_mode=True,
            gate=gate,
            ollama=client,
            capacity=capacity,  # type: ignore[arg-type]  # fresh() is all it reads
            recheck_s=RECHECK_S,
            clock=time,
            sleep=time.sleep,
        )
        sw.unified_memory = False  # as on Linux, whatever the host (self-review 1)
        sw.start()
        r = Rig(sw, gate, time, ollama)
        if quarantine_over:
            time.now += DRAIN_S
        async with anyio.create_task_group() as tg:
            tg.start_soon(sw.run_unloader)
            await settle()
            yield r
            tg.cancel_scope.cancel()


def run(test: Callable[[], Awaitable[None]]) -> None:
    anyio.run(test)


# --- AS23: the light through one offline period, and the next ----------------------------


@pytest.mark.td("AS23")
def test_the_light_goes_green_yellow_red_and_a_new_period_starts_yellow(sdir):
    ollama = FakeOllama("llama3:8b")
    ollama.lag = 3  # still listed for three reads after its unload: under 15 s

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            assert r.light() == Light("green", None, None)
            lease = r.gate.try_acquire("/api/chat", "rq1")
            await r.sw.set_offline("maintenance", "ops")
            assert r.light() == Light("yellow", "jobs finishing", None)
            await r.time.advance(3)
            assert r.light() == Light("yellow", "jobs finishing", None)
            assert ollama.requests == []  # nothing is unloaded while a slot is held
            assert isinstance(lease, Lease)
            lease.finish(clean=True)
            await r.time.advance(1)
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(2)
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(2)
            red = r.light()
            assert (red.light, red.reason) == ("red", None)
            assert red.cleared_at is not None
            # Online, a model loaded, offline again: yellow at once, never the earlier red.
            await r.sw.set_online("ops")
            assert r.light() == Light("green", None, None)
            ollama.loaded.append("qwen3:14b")
            await r.sw.set_offline("again", "ops")
            assert r.light() == Light("yellow", "unloading models", None)

    run(main)


# --- AS23: red needs the GPU confirmed free (#306 F13, #310) -----------------------------


@pytest.mark.td("AS23")
@pytest.mark.parametrize(
    ("doc", "why"),
    [
        ({"source": "other"}, "no proof of release from 'other'"),
        # #313: auto found no probe, or a pinned `none` turned it off (#317 F2)
        ({"source": "none", "devices": []}, NO_PROBE_FOUND),
        (  # #317 F1: a probe that ran and hid every GPU names why, not a missing probe
            {"source": "none", "warnings": ["CUDA_VISIBLE_DEVICES hides every GPU"]},
            "no proof of release from 'none': CUDA_VISIBLE_DEVICES hides every GPU",
        ),
    ],
)
def test_no_evidence_of_free_gpu_memory_is_never_red(sdir, caplog, doc, why):
    """A source that can't prove a release keeps the light yellow (#306 F13): one reading
    before the unload, which records nothing to wait for, then one after each empty read,
    which fails the pass at once rather than once a second through the window."""
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, doc)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            reason = f"unload failed: GPU memory not confirmed free: {why}"
            assert r.light() == Light("yellow", reason, None)
            reads = capacity.ps_reads_at
            assert reads[:2] == [1, 2]  # before the unload, then after the empty read
            assert all(b - a == 2 for a, b in zip(reads[1:], reads[2:], strict=False))
            await r.time.advance(120)  # retried with the backoff, never red
            assert r.light() == Light("yellow", reason, None)

    with caplog.at_level(logging.WARNING, logger=admin_module.log.name):
        run(main)
    assert [m for m in caplog.messages if "GPU memory" in m] == [
        f"unload failed: GPU memory not confirmed free: {why}"
    ]


@pytest.mark.td("AS23")
@pytest.mark.parametrize(
    ("doc", "why"),
    [
        (
            {"source": "unavailable", "error": "capacity probe timed out"},
            "capacity probe timed out",
        ),
        (RuntimeError("boom"), "capacity probe failed: RuntimeError"),
        (nvidia(device(0, basis="free_only")), "Ollama's share of device 0 unknown"),
        (nvidia(device(0), transition=True), "GPU memory changing"),
        (nvidia(), "no device measured"),
        (
            nvidia(
                {"index": 0, "uuid": "GPU-0", "basis": "free_plus_ollama", "ollama_used_bytes": 0}
            ),
            "device 0 not fully measured",
        ),
    ],
)
def test_a_failed_reading_before_the_unload_stays_yellow_until_a_restart(sdir, caplog, doc, why):
    """No reading before the unload (#310): tried `BASELINE_TRIES` times, then the light
    stays yellow and no later reading is taken, since none can prove it."""
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, doc)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            reason = f"unload failed: GPU memory not confirmed free: {NO_BASELINE}: {why}"
            assert r.light() == Light("yellow", reason, None)
            await r.time.advance(120)
            assert r.light() == Light("yellow", reason, None)
            assert capacity.ps_reads_at == [1] * BASELINE_TRIES

    with caplog.at_level(logging.WARNING, logger=admin_module.log.name):
        run(main)


@pytest.mark.td("AS23")
def test_unknown_size_vram_is_a_failed_baseline(sdir):
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = "6 GB"
    capacity = FakeCapacity(ollama, nvidia(device(0)))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            why = f"unload failed: GPU memory not confirmed free: {NO_BASELINE}: size_vram unknown"
            assert r.light() == Light("yellow", why, None)

    run(main)


# --- AS23: the NVIDIA proof of release (#310; the overseer's replays on #306's a27c388) ----


def gpu(free_mib: int, share_mib: int, total_mib: int = 24000) -> dict:
    return nvidia(device(share_mib * MIB, free=free_mib * MIB, total=total_mib * MIB))


def not_back(mib: int, on: str = "") -> str:
    return f"unload failed: GPU memory not confirmed free: {mib} MiB not yet back{on}"


def unseen(mib: int) -> str:
    return f"unload failed: GPU memory not confirmed free: {mib} MiB {UNATTRIBUTED}"


ON_0 = " on device 0"


@pytest.mark.td("AS23")
def test_a_confirmed_release_turns_red(sdir):
    """Ollama holds 6,000 MiB with 2,000 MiB free; red once free memory has risen by 80% of
    that share (the pinned build's own rule), with Ollama's share then 0."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(5000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light() == Light("yellow", "unloading models", None)  # read again
            capacity.docs = [gpu(6800, 0)]
            await r.time.advance(2)
            assert r.light().light == "red"
            assert capacity.ps_reads_at[0] == 1  # the baseline came before the unload

    run(main)


@pytest.mark.td("AS23")
def test_a_runner_expired_before_the_baseline_is_still_waited_for(sdir):
    """#306 F13: the runner expired after `/api/ps` listed it, so Ollama's share reads 0
    while the driver holds its memory. `size_vram` sets the target (2,000 + 80% of
    6,000 MiB), so the flat 2,000 MiB is never red."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", unseen(4800), None)
            await r.time.advance(120)
            assert r.light() == Light("yellow", unseen(4800), None)
            capacity.docs = [gpu(6800, 0)]
            await r.time.advance(60)  # the retry's reading shows it back
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_an_already_empty_first_list_is_never_red_on_nvidia(sdir):
    """#342 F1: nothing listed, so no release measured in this offline period: yellow before
    and after a flat-then-step return (ruling A on #133)."""
    ollama = FakeOllama()
    capacity = FakeCapacity(ollama, gpu(2000, 0), gpu(2000, 0), gpu(2000, 0), gpu(8000, 0))
    why = f"unload failed: GPU memory not confirmed free: {NO_RELEASE}"

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light() == Light("yellow", why, None)
            await r.time.advance(120)  # the retries read the GPU again: flat, then the step
            assert r.light() == Light("yellow", why, None)
            assert len(capacity.ps_reads_at) >= 4

    run(main)


@pytest.mark.td("AS23")
def test_a_model_measured_after_an_empty_first_list_can_turn_red(sdir):
    """#342 F1: the period's first list is empty, a local client then loads a model, and the
    retry measures and unloads it: that release, proved, turns the light red."""
    ollama = FakeOllama()
    capacity = FakeCapacity(ollama, gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light().reason == f"unload failed: GPU memory not confirmed free: {NO_RELEASE}"
            ollama.loaded.append("llama3:8b")
            ollama.vram["llama3:8b"] = 6000 * MIB
            capacity.docs = [gpu(2000, 6000), gpu(6800, 0)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_new_allocation_after_the_list_empties_is_never_red(sdir):
    """#306 F18: after the list read empty a local client loaded a smaller model. Free
    memory passed the target, but Ollama holds memory again: that is no release."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(7000, 1000))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            why = "unload failed: GPU memory not confirmed free: Ollama holds 1000 MiB on device 0"
            assert r.light() == Light("yellow", why, None)

    run(main)


@pytest.mark.td("AS23")
@pytest.mark.parametrize(
    ("reload", "after", "red", "short"),
    [
        ((1000, 1000), 2000, False, 5600),
        ((2000, 6000), 6800, False, 1200),
        ((2000, 6000), 8000, True, 0),
    ],
)
def test_a_reload_discharges_an_earlier_release_only_with_proof(sdir, reload, after, red, short):
    """#306 F19: the first release (target 6,800 MiB) never came back; a reload after the
    5 s recovery timeout whose reading doesn't show that target leaves it standing, plus the
    reload's own (#342 F22). A reload whose free memory plus Ollama's share only equals that
    target adds its rise too (#346): the reading can't tell it from another runner, so the
    release waits for all the memory back."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(4800, ON_0), None)
            await r.sw.set_online("ops")
            ollama.loaded.append("llama3:8b")
            ollama.vram["llama3:8b"] = reload[1] * MIB
            capacity.docs = [gpu(*reload), gpu(after, 0)]
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            if red:
                assert r.light().light == "red"
            else:
                assert r.light() == Light("yellow", "unloading models", None)
                await r.time.advance(UNLOAD_CONFIRM_S)
                assert r.light() == Light("yellow", not_back(short, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_model_found_by_the_red_re_check_is_measured_before_its_unload(sdir):
    """#306 F2: a model loaded while red is measured by the re-check that lists it, so its
    release is waited for too."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB  # a GPU release, measured: red can follow
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(6800, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light().light == "red"
            ollama.loaded.append("qwen3:14b")
            ollama.vram["qwen3:14b"] = 4000 * MIB
            capacity.docs = [gpu(1000, 4000), gpu(1000, 0)]
            await r.time.advance(RECHECK_S + UNLOAD_CONFIRM_S + 2)
            assert r.light() == Light("yellow", not_back(3200, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_failed_reading_at_the_red_re_check_stands_though_its_unload_is_refused(sdir):
    """#342 round 2 F7: a model the red re-check lists isn't unloaded there, so a failed
    reading of it is kept at once, though its unload is later refused (404)."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB  # a GPU release, measured: red can follow
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(6800, 0))
    unavailable = {"source": "unavailable", "error": "capacity probe timed out"}

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light().light == "red"
            ollama.loaded.append("qwen3:14b")
            ollama.vram["qwen3:14b"] = 4000 * MIB
            ollama.rejecting.add("qwen3:14b")
            capacity.docs = [unavailable] * BASELINE_TRIES + [gpu(8000, 0)]

            def gone() -> None:
                refused = any(b and b["model"] == "qwen3:14b" for _, b in ollama.unloads())
                if refused and "qwen3:14b" in ollama.loaded:
                    ollama.loaded.remove("qwen3:14b")  # expired on its own

            ollama.on_ps = gone
            await r.time.advance(RECHECK_S + BASELINE_TRIES + UNLOAD_CONFIRM_S + 4)
            why = f"{NO_BASELINE}: capacity probe timed out"
            assert r.light() == Light(
                "yellow", f"unload failed: GPU memory not confirmed free: {why}", None
            )

    run(main)


@pytest.mark.td("AS23")
def test_a_model_loaded_and_gone_between_empty_reads_is_measured(sdir):
    """Self-review F1: with nothing pending, a model a local client loaded and dropped
    between two empty reads is measured when listed, and its release waited for."""
    ollama = FakeOllama()
    capacity = FakeCapacity(ollama, gpu(8000, 0))
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 3:  # the second read of the window lists a model
            ollama.loaded.append("x")
            ollama.vram["x"] = 3000 * MIB
            capacity.docs = [gpu(5000, 3000), gpu(5000, 0)]
        elif len(reads) == 4:
            ollama.loaded.remove("x")  # gone, its memory not back yet

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(2400, ON_0), None)
            assert capacity.ps_reads_at[:2] == [
                2,
                3,
            ]  # the first empty read's reading, then x measured

    run(main)


@pytest.mark.td("AS23")
def test_another_programs_allocation_on_a_device_ollama_left_alone_is_no_hold(sdir):
    """Self-review F2: two GPUs, the model on device 0; device 1, where Ollama holds
    nothing, loses 1 MiB to another program. The release on device 0 is back: red."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    two = nvidia(device(6000 * MIB, free=2000 * MIB), device(0, index=1, free=20000 * MIB))
    after = nvidia(device(0, free=8000 * MIB), device(0, index=1, free=19999 * MIB))
    capacity = FakeCapacity(ollama, two, after)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_wddm_reading_credited_from_api_ps_proves_a_release(sdir):
    """Self-review F3: on Windows' WDDM the probe credits Ollama's share from `/api/ps`
    (`free_plus_ps`); the same rule applies."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    wddm = nvidia(device(6000 * MIB, basis="free_plus_ps", free=2000 * MIB))
    capacity = FakeCapacity(ollama, wddm, gpu(4000, 0), gpu(6800, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light().light == "red"
            assert len(capacity.ps_reads_at) == 3  # the baseline, 4,000 MiB, then 6,800

    run(main)


@pytest.mark.td("AS23")
def test_a_failed_reading_after_the_empty_list_is_read_again_and_reported(sdir):
    """Self-review F5: with a good baseline, an `unavailable` reading after the empty list
    is read again each second through the window and is the recorded reason at its close."""
    ollama = FakeOllama("llama3:8b")
    unavailable = {"source": "unavailable", "error": "capacity probe timed out"}
    capacity = FakeCapacity(ollama, gpu(2000, 0), unavailable)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            why = "unload failed: GPU memory not confirmed free: capacity probe timed out"
            assert r.light() == Light("yellow", why, None)
            assert len(capacity.ps_reads_at) > 10

    run(main)


@pytest.mark.td("AS23")
def test_a_pending_release_carries_into_a_period_whose_first_list_is_empty(sdir):
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            await r.sw.set_online("ops")
            await r.sw.set_offline(None, "ops")  # nothing listed now: no release measured
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            none = f"unload failed: GPU memory not confirmed free: {NO_RELEASE}"
            assert r.light() == Light("yellow", none, None)
            # #342 F10: the old target met proves nothing of what ran while online.
            capacity.docs = [gpu(6800, 0)]
            await r.time.advance(60)
            assert r.light() == Light("yellow", none, None)
            # A model measured in this period: the old target stands, its own added (#342 F22).
            ollama.loaded.append("m")
            ollama.vram["m"] = 1000 * MIB
            capacity.docs = [gpu(2000, 1000), gpu(2800, 0)]
            await r.time.advance(60)
            assert r.light() == Light("yellow", not_back(4800, ON_0), None)
            capacity.docs = [gpu(7600, 0)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_same_name_reload_inside_the_window_is_measured_again(sdir):
    """#342 F3: a same-name 1,000 MiB reload after an empty read is measured again: its
    target, 7,800 MiB, replaces the first one, so 7,000 MiB free is no proof."""
    ollama = FakeOllama("m")
    ollama.vram["m"] = 6000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(6000, 0), gpu(7000, 1000), gpu(7000, 0))
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 3:  # after the empty second read
            ollama.loaded.append("m")
            ollama.vram["m"] = 1000 * MIB
        elif len(reads) == 4:
            ollama.loaded.remove("m")  # gone, its memory not back

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(800, ON_0), None)
            assert capacity.ps_reads_at[:3] == [1, 2, 3]  # baseline, empty read, reload

    run(main)


def two_gpus(free0: int, share0: int, free1: int, share1: int) -> dict:
    return nvidia(
        device(share0 * MIB, free=free0 * MIB),
        device(share1 * MIB, index=1, free=free1 * MIB),
    )


@pytest.mark.td("AS23")
def test_a_model_back_after_another_in_its_place_is_measured_again(sdir):
    """#342 F3: [a] -> [b] -> [a] -> []: a, back on GPU 0, is measured again though its name
    and summed size_vram match the first listing, so b's met target is no proof."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=1000 * MIB, b=1000 * MIB)
    capacity = FakeCapacity(
        ollama,
        two_gpus(2000, 1000, 5000, 0),  # a's baseline: 2,800 MiB on device 0
        two_gpus(3000, 0, 4000, 1000),  # b listed: a's back, b's target 4,800 on device 1
        two_gpus(2000, 1000, 5000, 0),  # a listed again: b's back, a's target 2,800 again
        two_gpus(2000, 0, 5000, 0),  # empty: a's runner gone, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 3:
            ollama.loaded[:] = ["a"]
        elif len(reads) == 4:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(800, ON_0), None)
            assert capacity.ps_reads_at[:4] == [1, 2, 3, 4]

    run(main)


@pytest.mark.td("AS23")
def test_a_model_listed_late_in_the_window_is_measured_past_its_end(sdir, monkeypatch):
    """#342 F6: b, listed during confirmation, is measured though its reading answers
    after the window's end, so the next pass stays yellow while b's memory is held."""
    windows: list[anyio.CancelScope] = []  # the test closes the window (#342 F23)

    def window(_: float) -> anyio.CancelScope:
        windows.append(anyio.CancelScope())
        return windows[-1]

    class Anyio:
        move_on_after = staticmethod(window)
        __getattr__ = staticmethod(lambda name: getattr(anyio, name))

    monkeypatch.setattr(admin_module, "anyio", Anyio())
    ollama = FakeOllama("a")
    ollama.vram.update(a=1000 * MIB, b=1000 * MIB)
    capacity = FakeCapacity(
        ollama,
        two_gpus(2000, 1000, 5000, 0),  # a's baseline: 2,800 MiB on device 0
        two_gpus(3000, 0, 4000, 1000),  # b's, late: a's back, b's target 4,800 on device 1
        two_gpus(3000, 0, 4000, 0),  # empty: b's runner gone, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 3:
            ollama.loaded.clear()

    ollama.on_ps = client
    late = anyio.Event()

    async def slow() -> None:
        if len(capacity.ps_reads_at) == 2:  # b's reading
            await late.wait()

    capacity.before = slow

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            with anyio.fail_after(5):
                while len(capacity.ps_reads_at) < 2:
                    await anyio.sleep(0.01)
            windows[-1].cancel()  # the window's end passes while b's reading is out
            late.set()
            with anyio.fail_after(5):
                while r.light().reason != f"unload failed: {NOT_CONFIRMED}":
                    await anyio.sleep(0.01)
            await r.time.advance(UNLOAD_CONFIRM_S + 3)
            assert r.light() == Light("yellow", not_back(800, " on device 1"), None)

    run(main)


@pytest.mark.td("AS23")
def test_going_online_cancels_a_measurement_inside_the_window(sdir):
    """#342 F6, F10: going online cancels a confirmation read's measurement at once, so b's
    release stays unproved: the next period stays yellow after c's release."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=1000 * MIB, b=1000 * MIB)
    capacity = FakeCapacity(ollama, two_gpus(2000, 1000, 5000, 0), two_gpus(3000, 0, 5000, 0))
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]

    ollama.on_ps = client

    out = anyio.Event()  # set only at the end: b's reading answers no sooner

    async def hang() -> None:
        if len(capacity.ps_reads_at) == 2:
            await out.wait()

    capacity.before = hang

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            try:
                await r.sw.set_offline(None, "ops")
                await r.time.advance(2)
                assert len(capacity.ps_reads_at) == 2  # b's reading is out
                await r.sw.set_online("ops")
                await settle()
                ollama.loaded.clear()
                await r.sw.set_offline(None, "ops")
                await r.time.advance(2)
                why = f"unload failed: GPU memory not confirmed free: {UNMEASURED}"
                assert r.light() == Light("yellow", why, None)
                ollama.vram["c"] = 1000 * MIB
                ollama.loaded[:] = ["c"]
                capacity.docs = [two_gpus(2000, 1000, 4000, 0), two_gpus(3000, 0, 4000, 0)]
                await r.time.advance(60)
                assert ("/api/generate", {"model": "c", "keep_alive": 0}) in ollama.unloads()
                assert r.light() == Light("yellow", why, None)
            finally:
                out.set()

    run(main)


@pytest.mark.td("AS23")
@pytest.mark.parametrize(("status", "red"), [(404, True), (500, False)])
def test_a_failed_baseline_stands_only_for_an_unload_that_could_have_started(sdir, status, red):
    """#342 F5, F9: a failed baseline is dropped when Ollama refused the unload (4xx), and
    kept until a restart when it may have started (5xx)."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    ollama.generate_status = status
    unavailable = {"source": "unavailable", "error": "capacity probe timed out"}
    capacity = FakeCapacity(ollama, unavailable)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(BASELINE_TRIES)
            reason = r.light().reason
            assert reason is not None and f"HTTP {status}" in reason
            ollama.generate_status = 200
            capacity.docs = [gpu(2000, 6000), gpu(6800, 0)]
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            if red:
                assert r.light().light == "red"
            else:
                why = f"{NO_BASELINE}: capacity probe timed out"
                assert r.light() == Light(
                    "yellow", f"unload failed: GPU memory not confirmed free: {why}", None
                )
                assert len(capacity.ps_reads_at) == BASELINE_TRIES

    run(main)


@pytest.mark.td("AS23")
def test_a_same_name_reload_with_no_empty_read_is_measured_by_its_size(sdir):
    """#342 F3, self-review 3: the scheduler reloads `m` (1,000 MiB) between two reads, so
    no read is empty; its changed `size_vram` has it measured again."""
    ollama = FakeOllama("m")
    ollama.vram["m"] = 6000 * MIB
    ollama.lag = 1
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(7000, 1000), gpu(7000, 0))
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:  # still listed, now the reload
            ollama.vram["m"] = 1000 * MIB
            ollama._leaving.clear()
        elif len(reads) == 3:
            ollama.loaded.remove("m")  # gone, its memory not back

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(800, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_going_online_mid_unload_keeps_the_baseline(sdir):
    """Self-review 1: `online` cancels the pass with the unload out, which may have begun
    the release, so the baseline stands into the next period (#342 F1, F10, F25)."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    ollama.post_gate = anyio.Event()
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert ollama.held_posts == 1  # sent, unanswered
            await r.sw.set_online("ops")
            ollama.post_gate = None
            ollama.loaded.clear()  # gone, its memory not back
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            none = f"unload failed: GPU memory not confirmed free: {NO_RELEASE}"
            assert r.light() == Light("yellow", none, None)
            ollama.loaded.append("m")
            ollama.vram["m"] = 1000 * MIB
            capacity.docs = [gpu(2000, 1000), gpu(2800, 0)]
            await r.time.advance(60)
            assert r.light() == Light("yellow", not_back(4800, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_good_baseline_stands_though_ollama_refused_the_unload(sdir):
    """Self-review 2: the unload got a 404, but the model expired on its own afterwards
    with its memory still held; the measured baseline still waits for it."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    ollama.rejecting.add("llama3:8b")
    capacity = FakeCapacity(ollama, gpu(2000, 6000), gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            reason = r.light().reason
            assert reason is not None and "HTTP 404" in reason
            ollama.loaded.clear()
            await r.time.advance(UNLOAD_CONFIRM_S + 3)
            assert r.light() == Light("yellow", not_back(4800, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_failed_baseline_stands_once_any_unload_may_have_started(sdir):
    """#342 F5: one model's unload is refused (404), the other's accepted: a release began,
    so the failed baseline stands."""
    ollama = FakeOllama("a", "b")
    ollama.rejecting.add("a")
    capacity = FakeCapacity(ollama, {"source": "unavailable", "error": "timed out"})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(BASELINE_TRIES)
            ollama.rejecting.clear()
            capacity.docs = [gpu(8000, 0)]
            await r.time.advance(UNLOAD_CONFIRM_S + 5)
            why = f"{NO_BASELINE}: timed out"
            assert r.light() == Light(
                "yellow", f"unload failed: GPU memory not confirmed free: {why}", None
            )

    run(main)


@pytest.mark.td("AS23")
def test_an_estimated_share_never_discharges_a_pending_release(sdir):
    """#342 F8: a reload's WDDM reading credits 6,000 MiB from `/api/ps` against the
    8,400 MiB target, but an estimate discharges nothing: 8,000 MiB free stays yellow. Its
    free memory (3,000) doesn't show the earlier release back, so the reload's rise adds to
    the target, up to the 10,000 MiB most seen there (#346)."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 8000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 8000), gpu(2000, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            await r.sw.set_online("ops")
            ollama.loaded.append("llama3:8b")
            ollama.vram["llama3:8b"] = 6000 * MIB
            wddm = nvidia(device(6000 * MIB, basis="free_plus_ps", free=3000 * MIB))
            capacity.docs = [wddm, gpu(8000, 0)]
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(2000, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_an_estimated_share_after_the_empty_list_is_no_proof(sdir):
    """#342 F8, F20: an estimated share (`free_plus_ps`) of 0 with 7,000 MiB free passes
    the 6,800 MiB target, but proves nothing: the reading is taken again, and a measured one
    proves the release."""
    ollama = FakeOllama("llama3:8b")
    ollama.vram["llama3:8b"] = 6000 * MIB
    estimate = nvidia(device(0, basis="free_plus_ps", free=7000 * MIB))
    capacity = FakeCapacity(ollama, gpu(2000, 6000), estimate)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            text = f"device 0's Ollama {ESTIMATED}"
            assert r.light() == Light(
                "yellow", f"unload failed: GPU memory not confirmed free: {text}", None
            )
            assert len(capacity.ps_reads_at) > 10  # read again: not final
            capacity.docs = [gpu(7000, 0)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_cpu_only_model_sets_no_total_target(sdir):
    """#342 F4: a listed model with `size_vram` 0 sets no target and is no release
    measured (#342 round 3 self-review 1): yellow."""
    ollama = FakeOllama("cpu-model")
    capacity = FakeCapacity(ollama, gpu(8000, 0), gpu(7900, 0))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            none = f"unload failed: GPU memory not confirmed free: {NO_RELEASE}"
            assert r.light() == Light("yellow", none, None)

    run(main)


@pytest.mark.td("AS23")
def test_an_unseen_release_on_a_two_gpu_node_fails_the_baseline(sdir):
    """#342 F2: a listed runner no process holds, on two GPUs, can't be placed: the baseline
    fails and the light stays yellow until a restart."""
    ollama = FakeOllama("m")
    ollama.vram["m"] = 4000 * MIB
    capacity = FakeCapacity(ollama, two_gpus(2000, 0, 5000, 0), two_gpus(2000, 0, 8200, 0))
    why = f"unload failed: GPU memory not confirmed free: 4000 MiB {UNPLACED}"

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", why, None)
            await r.time.advance(120)
            assert r.light() == Light("yellow", why, None)

    run(main)


@pytest.mark.td("AS23")
def test_one_runners_overhead_never_covers_another_runners_missing_share(sdir):
    """#342 F4: with two models listed none of the listed size counts as credited, and on two
    GPUs it can't be placed: yellow, though b's memory comes back."""
    ollama = FakeOllama("a", "b")
    ollama.vram.update(a=160 * MIB, b=800 * MIB)
    capacity = FakeCapacity(ollama, two_gpus(2000, 0, 5000, 1100), two_gpus(2000, 0, 6100, 0))
    why = f"unload failed: GPU memory not confirmed free: 960 MiB {UNPLACED}"

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", why, None)

    run(main)


@pytest.mark.td("AS23")
def test_an_allocation_seen_between_empty_lists_is_waited_for(sdir):
    """#342 F11: Ollama's 1,000 MiB on GPU 1 after the empty list (b, never listed) joins the
    pending release, so a's met target is no proof while b's memory is held."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 6000 * MIB
    capacity = FakeCapacity(
        ollama,
        two_gpus(2000, 6000, 4000, 0),  # a's baseline: 6,800 MiB on device 0
        two_gpus(6800, 0, 3000, 1000),  # b on device 1: its target 3,800
        two_gpus(6800, 0, 3000, 0),  # b's runner gone, its memory not back
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(800, " on device 1"), None)
            capacity.docs = [two_gpus(6800, 0, 3800, 0)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_changed_listing_with_the_same_summed_size_is_measured(sdir):
    """#342 F13: [a: 800, b: 200] on GPU 0, then [a: 1,000] on GPU 1, then empty: the
    same summed size_vram, but a new entry, so it is measured and holds the light."""
    ollama = FakeOllama("a", "b")
    ollama.vram.update(a=800 * MIB, b=200 * MIB)
    capacity = FakeCapacity(
        ollama,
        # The baseline: 2,800 MiB on device 0, with nothing in use outside Ollama, so two
        # listed models leave no unplaced memory (#342 F4).
        nvidia(
            device(1000 * MIB, free=2000 * MIB, total=3000 * MIB),
            device(0, index=1, free=5000 * MIB, total=5000 * MIB),
        ),
        two_gpus(2800, 0, 4000, 1000),  # a reloaded on device 1: its target 4,800
        two_gpus(2800, 0, 4000, 0),  # empty: a's runner gone, its memory not back
    )
    reads: list[int] = []
    measured: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama._leaving.clear()  # or the fake drops the new `a` as the unloaded one (#347)
            ollama.loaded[:] = ["a"]
            ollama.vram["a"] = 1000 * MIB
        elif len(reads) == 3:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            measure = r.sw._measure_in_window

            async def spy() -> Baseline | None:
                measured.append(len(reads))
                return await measure()

            r.sw._measure_in_window = spy  # type: ignore[method-assign]
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(800, " on device 1"), None)
            assert capacity.ps_reads_at[:3] == [1, 2, 3]
            assert measured == [2]  # the changed listing itself was measured

    run(main)


@pytest.mark.td("AS23")
def test_another_runners_share_never_discharges_a_departed_runners_release(sdir):
    """#342 F14: b's reading would meet a's target only counting b's own share; free memory
    alone doesn't, so the target stands. b was in the listing the 6,800 MiB target came from, so
    its retry adds nothing (#373 F2)."""
    ollama = FakeOllama("a", "b")
    ollama.vram.update(a=1000 * MIB, b=5000 * MIB)
    ollama.rejecting.add("b")
    # Nothing in use outside Ollama at the baseline, so two listed models leave no
    # unplaced memory (#342 F4).
    capacity = FakeCapacity(ollama, gpu(2000, 6000, 8000))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            reason = r.light().reason
            assert reason is not None and "HTTP 404" in reason
            ollama.rejecting.discard("b")
            ollama.loaded[:] = ["b"]
            capacity.docs = [gpu(2000, 5000, 8000), gpu(6000, 0, 8000)]
            await r.time.advance(UNLOAD_CONFIRM_S + 3)
            assert r.light() == Light("yellow", not_back(800, ON_0), None)
            capacity.docs = [gpu(6800, 0, 8000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_zero_share_reading_ends_the_deduplication_of_an_earlier_rise(sdir):
    """#373 F2: a share (600 MiB) seen after the empty list adds its 480 MiB rise; a reading
    with no share then shows that runner gone, so a later allocation of the same size is a
    new one and adds its own rise. Red at 9,600 MiB free would leave its 600 MiB held."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 5000 * MIB
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b: target 8,480; stacked 9,480
        gpu(8000, 0, 12000),  # b's runner gone, its memory not back
        gpu(8400, 600, 12000),  # c, the same size: stacked 9,960
        gpu(9600, 0, 12000),  # c's runner gone, its memory not back
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_share_first_seen_after_a_listed_runner_is_a_new_allocation(sdir):
    """#375: b listed (600 MiB), the list empty, and a 600 MiB share on the first reading after
    it, with no name: a runner loaded since that read, so it adds its own 480 MiB rise, though b's
    rise is the same size. Red at 9,600 MiB free would leave its 600 MiB held."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b listed: stacked 9,480
        gpu(8400, 600, 12000),  # the empty list, another 600 MiB share: stacked 9,960
        gpu(9600, 0, 12000),  # gone, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 3:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_an_unnamed_share_read_again_adds_nothing(sdir):
    """#375: after a listed runner, a 600 MiB share seen twice in a row with no listing between
    adds its 480 MiB rise once: the second reading has the same rise, so it is a reread."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b listed: stacked 9,480
        gpu(8400, 600, 12000),  # a new share: stacked 9,960
        gpu(8400, 600, 12000),  # the same share read again: adds nothing
        gpu(9600, 0, 12000),  # gone, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 3:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


def _dev(free_mib: int, share_mib: int, total_mib: int = 12000, uuid: str = "u") -> dict:
    return {uuid: (0 if uuid == "u" else 1, free_mib * MIB, total_mib * MIB, share_mib * MIB)}


def _listed(devs: dict, name: str, size_mib: int, period: int = 1) -> Baseline:
    return gpu_baseline(devs, size_mib * MIB, 1, frozenset({(period, name, size_mib * MIB)}))


@pytest.mark.td("AS23")
def test_a_sample_measuring_no_share_is_not_an_earlier_sample(sdir):
    """#375 F1: a sample that measures nothing (an over-total or unattributed one, no device kept)
    between a listed runner and a new 600 MiB share doesn't make the share a reread of the
    listing, and a sample on device 1 doesn't make a first share on device 0 one."""
    del sdir
    a = _dev(5000, 5000)
    pending = _listed(a, "a", 5000).merged(_listed(_dev(8000, 600), "b", 600), _dev(8000, 600))
    share = _dev(8400, 600)
    blank = pending.merged(gpu_allocated({}), {})
    assert blank.merged(gpu_allocated(share), share).devices["u"][1] == 9960 * MIB
    two = {**_dev(8000, 600), **_dev(8000, 0, uuid="v")}
    p2 = _listed(two, "b", 600).merged(_listed(two, "b", 600), two)
    other = _dev(8000, 600, uuid="v")
    after = p2.merged(gpu_allocated(other), other)
    assert set(after.unnamed) == {"v"}
    assert after.devices["v"][1] == (8000 + 480) * MIB  # its own target
    # F2: u's own sample doesn't make v's first one a reread: v adds its own rise (up to its cap)
    both = {**_dev(8000, 600), **_dev(7000, 600, uuid="v")}
    p3 = _listed(both, "b", 600).merged(_listed(both, "b", 600), both)
    mix = {**_dev(8000, 600), **_dev(6000, 600, uuid="v")}
    p3 = p3.merged(gpu_allocated({"u": mix["u"]}), {"u": mix["u"]})
    before = p3.devices["v"][1]
    p3 = p3.merged(gpu_allocated({"v": mix["v"]}), {"v": mix["v"]})
    assert p3.devices["v"][1] > before  # a reread would add nothing


@pytest.mark.td("AS23")
def test_a_growing_unnamed_share_adds_its_rise_over_an_earlier_listed_one(sdir):
    """#375 F1: b listed with a 100 MiB share, a sample at the pending target (no new rise), then
    600 MiB with no listing: the listed 100 MiB rise doesn't mask the unnamed growth, so the
    target stacks the whole 480 MiB (a per-device target assertion; red at 9,800 would be early)."""
    del sdir
    a = _dev(5000, 5000)
    p = _listed(a, "a", 5000).merged(_listed(_dev(8000, 100), "b", 100), _dev(8000, 100))
    first = p.devices["u"][1]
    same = _dev(first // MIB + 1, 100)
    p = p.merged(gpu_allocated(same), same)
    held = p.devices["u"][1]  # the sample's own target: it added no rise
    assert held == (first // MIB + 1 + 80) * MIB
    assert p.unnamed["u"] == (80 * MIB, 0)
    grown = _dev(8000, 600)
    after = p.merged(gpu_allocated(grown), grown)
    assert after.devices["u"][1] == held + 480 * MIB


@pytest.mark.td("AS23")
def test_three_growing_unnamed_shares_stack_only_their_total_rise(sdir):
    """#375 overseer F1: a listed 5,000 MiB then b listed at 100 MiB (9,080), then unnamed shares
    of 300, 500 and 600 MiB at the same free memory. Each adds only its growth (240, 160, 80), so
    the target reaches 9,560 MiB, not 9,720: the credit recorded is the total already stacked."""
    del sdir
    p = _listed(_dev(5000, 5000), "a", 5000).merged(
        _listed(_dev(8000, 100), "b", 100), _dev(8000, 100)
    )
    assert p.devices["u"][1] == 9080 * MIB
    for share, want in ((300, 9320), (500, 9480), (600, 9560)):
        s = _dev(8800, share)
        p = p.merged(gpu_allocated(s), s)
        assert p.devices["u"][1] == want * MIB
    assert p.unnamed["u"] == (480 * MIB, 480 * MIB)


@pytest.mark.td("AS23")
def test_a_share_that_sets_a_devices_first_target_counts_its_rise_when_it_grows(sdir):
    """#375 overseer F1: listed a on device u (target 9,000); device v gets its first target from
    an unnamed 600 MiB share at 7,900 free (8,380), then the share grows to 700 at 7,800 free.
    The rise grew 480 -> 560, so only 80 more is added (8,460), not the whole 560 (cap 8,500)."""
    del sdir
    p = _listed(_dev(5000, 5000), "a", 5000)
    first = _dev(7900, 600, uuid="v")
    p = p.merged(gpu_allocated(first), first)
    assert p.devices["v"][1] == 8380 * MIB
    assert p.unnamed["v"] == (480 * MIB, 480 * MIB)
    grown = _dev(7800, 700, uuid="v")
    p = p.merged(gpu_allocated(grown), grown)
    assert p.devices["v"][1] == 8460 * MIB


@pytest.mark.td("AS23")
def test_an_unnamed_sample_that_added_nothing_is_not_recorded_as_added(sdir):
    """#375 review F1: a smaller share after a larger one adds nothing, so a later, larger one
    isn't short by what it never added. One device, total 12,000 MiB."""
    del sdir
    p = _listed(_dev(5000, 7000), "a", 7000).merged(
        _listed(_dev(8000, 600), "b", 600), _dev(8000, 600)
    )
    for free, share in ((11100, 600), (10000, 300)):
        s = _dev(free, share)
        p = p.merged(gpu_allocated(s), s)
    covered = p.devices["u"][1]
    s = _dev(10000, 750)
    p = p.merged(gpu_allocated(s), s)
    assert p.devices["u"][1] - covered == min(600 * MIB, 12000 * MIB - covered)


@pytest.mark.td("AS23")
def test_a_listing_ends_the_run_of_unnamed_samples(sdir):
    """#375 F2: b listed, a share read (new, 240 MiB), c listed, then a share of c's size with no
    listing is new again, not a reread of the earlier share."""
    del sdir
    p = _listed(_dev(5000, 5000), "a", 5000).merged(
        _listed(_dev(8000, 300), "b", 300), _dev(8000, 300)
    )
    s1 = _dev(8200, 300)
    p = p.merged(gpu_allocated(s1), s1)
    assert set(p.unnamed) == {"u"}
    c = _dev(8400, 300)
    p = p.merged(_listed(c, "c", 300), c)
    assert not p.unnamed
    s2 = _dev(8600, 300)
    assert p.merged(gpu_allocated(s2), s2).devices["u"][1] > p.devices["u"][1]


@pytest.mark.td("AS23")
def test_the_same_model_listed_again_after_an_empty_list_is_a_new_runner(sdir):
    """#373 F1: b listed (600 MiB), the list empty with no share read, b listed again with
    the same name and size: the reading with no share shows the first runner gone, so the
    second adds its own rise, and red at 9,600 MiB free would leave its 600 MiB held."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b listed: stacked 9,480
        gpu(8000, 0, 12000),  # the empty list: b's runner gone, its memory not back
        gpu(8400, 600, 12000),  # b listed again: stacked 9,960
        gpu(9600, 0, 12000),  # gone again, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 3:
            ollama.loaded.clear()
        elif len(reads) == 4:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 5:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]  # exactly the two runners' rises, no more
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_listing_with_no_gpu_source_still_ends_the_unnamed_run(sdir):
    """#375 overseer F1: a listed (9,000), an empty list with an unnamed 600 MiB share (9,480), b
    listed while the probe reports no source, an empty list with the same share again: the
    listing ended the first run, so the second adds its own 480 (9,960) and red at 9,600 MiB
    free would leave 360 MiB held. 12,000 MiB device."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8400, 600, 12000),  # the empty list, an unnamed share: 9,480
        {"source": "none", "devices": []},  # b listed, no measurement
        gpu(8400, 600, 12000),  # the empty list, a share again: 9,960
        gpu(9600, 0, 12000),  # gone, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 3:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 4:
            ollama.loaded.clear()
        elif len(reads) == 2:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            capacity.docs = [gpu(9600, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "yellow"
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_listing_with_no_gpu_source_becomes_the_previous_listing(sdir):
    """#375 overseer F1 (round 4): a listed (9,000), b listed with a 600 MiB share (9,480), c
    listed while the probe reports no source, b back with the same name and size: c's listing
    showed b gone, so b's return adds its own 480 (9,960) and red at 9,600 MiB free would
    leave 360 MiB held. 12,000 MiB device."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB, c=300 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b listed: 9,480
        {"source": "none", "devices": []},  # c listed, no measurement
        gpu(8400, 600, 12000),  # b back: 9,960
        gpu(9600, 0, 12000),  # gone, its memory not back
    )
    sequence = {2: ["b"], 3: ["c"], 4: ["b"], 5: []}  # read number -> loaded runners
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) in sequence:
            ollama.loaded[:] = sequence[len(reads)]

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            capacity.docs = [gpu(9600, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "yellow"
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_the_same_model_back_after_an_empty_list_and_an_inconclusive_probe_is_new(sdir):
    """#373 F1: b listed (600 MiB), the list empty and the GPU probe unavailable, b listed again
    with the same name and size: the empty list was a departure, so the second adds its own
    rise (9,960), and red at 9,600 MiB free would leave its 400 MiB held."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b listed: stacked 9,480
        {"source": "unavailable", "error": "capacity probe timed out"},  # after the empty list
        gpu(8400, 600, 12000),  # b listed again: stacked 9,960
        gpu(9600, 0, 12000),  # gone again, its memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 3:
            ollama.loaded.clear()
        elif len(reads) == 4:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 5:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_zero_share_on_one_device_ends_its_deduplication_while_another_shows_one(sdir):
    """#373 F1: two devices; on device 0 b's 600 MiB share adds 480 MiB, then device 0 reads no
    share while device 1 still shows one, and c, the same size, appears on device 0: it adds
    its own rise (stacked 10,760 MiB), so red at 10,400 MiB would leave c's 600 MiB held."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 6000 * MIB

    def two(f0: int, s0: int, f1: int, s1: int) -> dict:
        return nvidia(
            device(s0 * MIB, free=f0 * MIB, total=12000 * MIB),
            device(s1 * MIB, index=1, free=f1 * MIB, total=12000 * MIB),
        )

    capacity = FakeCapacity(
        ollama,
        two(5000, 6000, 11000, 0),  # a's baseline on device 0: 9,800 MiB
        two(8600, 600, 11000, 0),  # b on device 0: stacked 10,280
        two(8600, 0, 10400, 600),  # b's runner gone; device 1 shows a share
        two(9200, 600, 10400, 600),  # c on device 0, the same size: stacked 10,760
        two(10400, 0, 10900, 0),  # c's runner gone, its memory not back
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light().light == "yellow"
            capacity.docs = [two(10400, 0, 10900, 0)]
            await r.time.advance(60)
            assert r.light().light == "yellow"
            capacity.docs = [two(10760, 0, 10900, 0)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_device_the_reading_omits_keeps_its_deduplication(sdir):
    """#373 F2: b's 600 MiB share on device 0 stacks to 10,280 MiB; a reading that lists only
    device 1 measures nothing on device 0, so it ends nothing there, and the same allocation
    read again adds nothing: red at the established 10,280 MiB."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 6000 * MIB

    def dev0(free: int, share: int) -> dict:
        return nvidia(
            device(share * MIB, free=free * MIB, total=12000 * MIB),
            device(0, index=1, free=11000 * MIB, total=12000 * MIB),
        )

    only1 = nvidia(device(0, index=1, free=11000 * MIB, total=12000 * MIB))
    capacity = FakeCapacity(
        ollama,
        dev0(5000, 6000),  # a's baseline on device 0: 9,800 MiB
        dev0(8600, 600),  # b on device 0: stacked 10,280
        only1,  # device 0 not measured
        dev0(8600, 600),  # the same allocation read again: adds nothing
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light().light == "yellow"
            capacity.docs = [dev0(10280, 0)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


def test_the_baseline_rule():
    def devs(*d: tuple[int, int, int, int]) -> dict:
        return {f"GPU-{i}": (i, f, t, u) for i, (f, t, u) in enumerate(x[1:] for x in d)}

    # Per device free + 80% of Ollama's share; in total free + 80% of the size_vram no
    # process holds, capped by what was in use. A device where Ollama holds nothing has no
    # target of its own (self-review F2).
    base = gpu_baseline(devs((0, 100, 2000, 500)), 1000)
    assert base.devices == {"GPU-0": (0, 500)}
    assert base.total == 100 + 400 + 400
    capped = gpu_baseline(devs((0, 990, 1000, 0)), 5000)
    assert capped.total == 990 + 8
    # Only `size_vram` no process holds is waited for in total (#342 F4): none, no target.
    assert gpu_baseline(devs((0, 100, 1000, 500)), 500).total == 0
    assert gpu_baseline(devs((0, 990, 1000, 0)), 0).total == 0
    # With two models holding VRAM listed, credited memory covers none of it (#342 F4):
    # one runner's overhead can't stand in for another's missing share.
    assert gpu_baseline(devs((0, 100, 2000, 1100)), 960).total == 0
    assert gpu_baseline(devs((0, 100, 2000, 1100)), 960, 2).total == 100 + 880 + 640
    # On two devices no reading can name the device holding it (#342 F2): the baseline fails.
    two = gpu_baseline(devs((0, 100, 1000, 500), (1, 200, 1000, 0)), 1000)
    assert two.error == f"GPU memory not confirmed free: 1 MiB {UNPLACED}"
    assert two.devices == {} and not two.discharged(devs((0, 1000, 1000, 0), (1, 1000, 1000, 0)))
    # All of it credited, two devices: per-device targets only.
    assert gpu_baseline(devs((0, 100, 1000, 500), (1, 200, 1000, 0)), 500).error is None
    assert gpu_recovered(capped, devs((0, 997, 1000, 0))) == (
        f"GPU memory not confirmed free: 1 MiB {UNATTRIBUTED}"
    )
    assert gpu_baseline("GPU memory not confirmed free: x", 0).error == (
        f"GPU memory not confirmed free: {NO_BASELINE}: x"
    )
    # Recovery: each device, then the total.
    assert gpu_recovered(base, devs((0, 900, 2000, 0))) is None
    assert gpu_recovered(base, devs((0, 499, 2000, 0))) == (
        "GPU memory not confirmed free: 1 MiB not yet back on device 0"
    )
    assert gpu_recovered(base, devs((0, 600, 2000, 0))) == (
        f"GPU memory not confirmed free: 1 MiB {UNATTRIBUTED}"
    )
    assert gpu_recovered(base, {"GPU-1": (1, 900, 1000, 0)}) == (
        "GPU memory not confirmed free: device 0 not measured"
    )
    # Merging keeps the higher target; an error stays.
    later = gpu_baseline(devs((0, 50, 2000, 1000)), 1000)
    merged = base.merged(later)
    assert merged.devices["GPU-0"] == (0, 850) and merged.total == base.total
    assert base.merged(gpu_baseline("x", 0)).error is not None
    # Discharge needs free memory alone at each target (#342 F14): a listed runner's share
    # is no evidence that a departed one's came back.
    assert base.discharged(devs((0, 900, 2000, 0)))
    assert not base.discharged(devs((0, 899, 2000, 0)))
    assert not base.discharged(devs((0, 500, 2000, 4000)))
    assert not base.discharged({"GPU-1": (1, 1000, 1000, 0)})
    assert not merged.merged(gpu_baseline("x", 0)).discharged(devs((0, 2000, 2000, 0)))
    # A share seen after the empty list is a new allocation to wait for (#342 F11).
    seen = gpu_allocated(devs((0, 100, 2000, 0), (1, 300, 2000, 1000)))
    assert seen.devices == {"GPU-1": (1, 1100)} and seen.total == 0
    # On A's device, B's share seen while A's release is unshown adds to A's target (F22).
    a = gpu_baseline(devs((0, 5000, 12000, 6000)), 6000)
    b = devs((0, 4000, 12000, 1000))
    both = a.merged(gpu_allocated(b), b)
    assert both.devices == {"GPU-0": (0, 10600)}
    assert gpu_recovered(both, devs((0, 10000, 12000, 0))) is not None
    # B read again as the same runner adds no more (#346); a larger one adds only the
    # difference, and none ever needs more than all of A's 11,000 MiB back.
    assert both.merged(gpu_allocated(b), b).devices == {"GPU-0": (0, 10600)}
    big = devs((0, 2000, 12000, 3000))
    assert both.merged(gpu_allocated(big), big).devices == {"GPU-0": (0, 11000)}
    b = devs((0, 10000, 12000, 1000))  # A's shown back: B's own target
    assert a.merged(gpu_allocated(b), b).devices == {"GPU-0": (0, 10800)}
    # Free plus B reaching A's target doesn't show A back (#346): B's rise adds to it, so
    # B's exit with its memory still held can't turn the light red.
    b = devs((0, 8800, 12000, 1000))
    eq = a.merged(gpu_allocated(b), b)
    assert eq.devices == {"GPU-0": (0, 10600)}
    assert gpu_recovered(eq, devs((0, 10000, 12000, 0))) is not None
    assert eq.merged(gpu_allocated(b), b).devices == {"GPU-0": (0, 10600)}
    # A single device's unplaced target takes the device's rise once, not twice (#346).
    pend = gpu_baseline(devs((0, 8000, 30000, 100)), 100)
    seen = devs((0, 7000, 30000, 3000))
    one = pend.merged(gpu_baseline(seen, 8000), seen)
    assert one.unplaced == {"GPU-0": (0, 14480)}
    assert gpu_recovered(one, devs((0, 12100, 30000, 0))) is not None
    # A share first read with free memory already at the old target is counted too: read
    # again once free memory falls short, it isn't added a second time (#346).
    top8 = Baseline({"GPU-0": (0, 8000)}, top={"GPU-0": 8000})
    r = devs((0, 8000, 20000, 1000))
    first = top8.merged(gpu_allocated(r), r)
    assert first.devices == {"GPU-0": (0, 8800)}
    assert first.merged(gpu_allocated(r), r).devices == {"GPU-0": (0, 8800)}
    # A device reading more than its total, one of two, is read again (#342 F26).
    odd = device(800, free=1300, total=2000)
    assert gpu_held(nvidia(odd, device(0, index=1, free=1900, total=2000))) == (
        f"GPU memory not confirmed free: device 0 {OVER}"
    )
    # A single device over its total is read again too (#364).
    assert gpu_held(nvidia(odd)) == f"GPU memory not confirmed free: device 0 {OVER}"


@pytest.mark.td("AS23")
def test_an_apple_reading_is_red_with_the_empty_list(sdir):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, {"source": "apple-metal", "devices": []})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            assert capacity.ps_reads_at == [1, 2]  # before the unload, after the empty read

    run(main)


@pytest.mark.td("AS23")
@pytest.mark.parametrize(
    "doc", [{"source": "unavailable", "error": "nvidia-smi not found"}, {"source": "none"}]
)
def test_a_node_the_operator_declared_without_a_gpu_is_red_with_no_reading(sdir, doc):
    """#313: `SERIATIM_NODE_CAPACITY_PROBE=cpu-only` is the operator's word that the node
    has no GPU, so the empty list is enough and no reading is taken, whatever one would
    say; `auto` finding no probe and a pinned `none` are no such word (the `none` case
    above, #317 F2)."""
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, doc)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            r.sw.no_gpu = True
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            assert capacity.ps_reads_at == []

    run(main)


@pytest.mark.td("AS23")
def test_a_failed_apple_reading_never_holds_unified_memory_yellow(sdir):
    """macOS has unified memory, so no GPU reading is taken there: an Apple probe that can't
    read its budget (`unavailable`) can't strand the light (#306 F21)."""
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, {"source": "unavailable", "error": "no budget"})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            r.sw.unified_memory = True
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            assert capacity.ps_reads_at == []

    run(main)


@pytest.mark.td("AS23")
def test_a_gpu_reading_answered_after_the_window_confirms_nothing(sdir):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, {"source": "none", "devices": []})
    rigs: list[Rig] = []

    async def late() -> None:
        rigs[0].time.now += UNLOAD_CONFIRM_S  # the measurement outlasts the window

    capacity.before = late

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            rigs.append(r)
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light() == Light("yellow", "unload failed: not confirmed within 15 s", None)

    run(main)


@pytest.mark.td("AS23")
def test_a_gpu_reading_before_a_read_that_ends_past_the_window_is_not_the_reason(sdir):
    """The GPU reading after the first empty read is no proof; the next `/api/ps` read ends
    past the deadline. That read confirms nothing, and the earlier reading is not reported
    as the cause: the reason is the window's own (self-review R3)."""
    ollama = FakeOllama("llama3:8b")
    unavailable = {"source": "unavailable", "error": "timed out"}
    capacity = FakeCapacity(ollama, nvidia(device(0)), unavailable)  # a baseline, then none
    rigs: list[Rig] = []

    def late() -> None:
        if ollama.ps_reads() == 3:  # the read after the GPU reading (counted as it starts)
            rigs[0].time.now += UNLOAD_CONFIRM_S

    ollama.on_ps = late

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            rigs.append(r)
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert capacity.ps_reads_at == [1, 2]
            assert r.light() == Light("yellow", "unload failed: not confirmed within 15 s", None)

    run(main)


@pytest.mark.parametrize(("platform", "unified"), [("darwin", True), ("linux", False)])
def test_macos_counts_as_unified_memory(sdir, platform, unified):
    assert AdminSwitch(sdir, test_mode=True, platform=platform).unified_memory is unified


def test_gpu_held_frees_unified_memory_only():
    assert gpu_held({"source": "apple-metal"}) is None
    assert gpu_held({"source": "none"}) == f"GPU memory not confirmed free: {NO_PROBE_FOUND}"
    assert gpu_held({"source": "none", "warnings": []}) == (
        f"GPU memory not confirmed free: {NO_PROBE_FOUND}"
    )
    assert gpu_held({"source": "none", "warnings": ["a", "b"]}) == (
        "GPU memory not confirmed free: no proof of release from 'none': a; b"
    )
    assert gpu_held({"source": "unavailable", "error": "x"}) == ("GPU memory not confirmed free: x")


@pytest.mark.td("AS23")
@pytest.mark.parametrize("name", ["visible-empty", "visible-minus-one"])
def test_a_hidden_gpu_holds_the_light_with_its_own_reason(name):
    """A `none` from NVIDIA hiding every device is no proof of a node without a GPU: the
    light's reason names the setting that hid them, not a missing probe (#317 F1). The
    report is the recorded case's `expected`, which test_nvidia's M8 test pins to the probe's
    replayed output."""
    probes = Path(__file__).parents[1] / "fixtures" / "probes" / "nvidia_b.json"
    doc = json.loads(probes.read_text(encoding="utf-8"))["cases"][name]["expected"]
    why = gpu_held(doc)
    assert why == (
        "GPU memory not confirmed free: no proof of release from 'none': "
        "CUDA_VISIBLE_DEVICES hides every GPU"
    )
    assert NO_PROBE_FOUND not in why


# --- AS24: the unload requests --------------------------------------------------------------


@pytest.mark.td("AS24")
def test_one_keep_alive_zero_per_model_on_generate_an_embedding_model_too(sdir, caplog):
    ollama = FakeOllama("llama3:8b", "nomic-embed-text:latest")
    ollama.embedding.add("nomic-embed-text:latest")
    caplog.set_level(logging.INFO, logger="seriatim_node.admin")

    async def main() -> None:
        async with rig(sdir, ollama) as r:

            def no_slot(*_a: object) -> object:
                raise AssertionError("an unload asked the gate for a slot")

            r.gate.try_acquire = no_slot  # type: ignore[method-assign]
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light().light == "red"
            assert [v.state.value for v in r.gate.slots()] == ["free"]

    run(main)
    assert ollama.unloads() == [
        ("/api/generate", {"model": "llama3:8b", "keep_alive": 0}),
        ("/api/generate", {"model": "nomic-embed-text:latest", "keep_alive": 0}),
    ]  # no `/api/embed` form: it could load a model that has gone (#306 F2)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("unload model=")]
    assert lines == [  # one line per request, with its route
        "unload model=llama3:8b path=/api/generate result=200",
        "unload model=nomic-embed-text:latest path=/api/generate result=200",
    ]


# --- AS25: failures, their backoff and their logging -----------------------------------------


@pytest.mark.td("AS25")
def test_a_failed_ps_read_is_yellow_warned_once_backs_off_and_clears(sdir, caplog):
    ollama = FakeOllama("llama3:8b")
    ollama.ps_status = 500
    caplog.set_level(logging.INFO, logger="seriatim_node.admin")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1 + 2 + 4 + 8 + 16 + 30)
            assert r.light() == Light("yellow", "unload failed: GET /api/ps: HTTP 500", None)
            # The delay doubles from 1 s to the re-check interval.
            assert r.time.sleeps[:6] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]
            ollama.ps_status = 200
            await r.time.advance(30)
            assert r.light().light == "red"

    run(main)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.getMessage().startswith("unload")
    ]
    assert warnings == ["unload failed: GET /api/ps: HTTP 500"]  # once, not once per retry
    assert any(
        r.levelno == logging.INFO and r.getMessage().startswith("unload recovered")
        for r in caplog.records
    )


@pytest.mark.td("AS25")
def test_each_offline_period_warns_of_its_own_failure(sdir, caplog):
    """A failure logged in one period is cleared with it: the next period's same failure
    is warned of again, and a period that never failed logs no recovery."""
    ollama = FakeOllama("llama3:8b")
    ollama.ps_status = 500
    caplog.set_level(logging.INFO, logger="seriatim_node.admin")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            for _ in range(2):
                await r.sw.set_offline(None, "ops")
                await r.time.advance(2)
                await r.sw.set_online("ops")
            ollama.ps_status = 200
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light().light == "red"

    run(main)
    unload_lines = [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.getMessage().startswith(("unload failed", "unload recovered", "unload error"))
    ]
    failed = (logging.WARNING, "unload failed: GET /api/ps: HTTP 500")
    cleared = (logging.INFO, "unload error cleared: the node went online")
    assert unload_lines == [failed, cleared, failed, cleared]


@pytest.mark.td("AS25")
def test_an_unreadable_or_deeply_nested_ps_body_is_a_failure_not_a_crash(sdir):
    """Whatever answers on Ollama's port can't stop the worker (#209's nesting too)."""

    def nested(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"[" * 200_000 + b"]" * 200_000)

    ollama = FakeOllama()
    ollama.handler = nested  # type: ignore[method-assign]

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light() == Light("yellow", "unload failed: GET /api/ps: unreadable body", None)

    run(main)


@pytest.mark.td("AS25")
def test_a_model_still_listed_after_15_s_is_a_failure(sdir):
    ollama = FakeOllama("llama3:8b")
    ollama.stuck.add("llama3:8b")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S - 1)
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(2)
            assert r.light() == Light(
                "yellow", "unload failed: still loaded after 15 s: llama3:8b", None
            )

    run(main)


@pytest.mark.td("AS25")
def test_a_failed_unload_names_its_route_and_model(sdir):
    ollama = FakeOllama("llama3:8b")
    ollama.generate_status = 500

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light() == Light(
                "yellow", "unload failed: POST /api/generate for llama3:8b: HTTP 500", None
            )

    run(main)


@pytest.mark.td("AS25")
@pytest.mark.parametrize(
    "body",
    [
        b'{"models": {}}',
        b'{"models": ""}',
        b'{"models": null}',
        b'{"models": [{"name": 7}]}',
        b'{"models": [{"name": ""}]}',
        b'{"models": [{}]}',
        # Status's parser's rules (#306 F10): an empty list that isn't UTF-8, or has a BOM,
        # and a name the outgoing request couldn't encode, which is never sent.
        '{"models": []}'.encode("utf-16"),
        b'\xef\xbb\xbf{"models": []}',
        b'{"models": [{"name": "\\ud800"}]}',
    ],
)
def test_a_ps_body_that_is_not_a_list_of_names_is_never_red(sdir, body):
    """An empty but malformed `models` leaves what is loaded unknown (#306 F1), as does a body
    status would call unreadable (#306 F10)."""
    ollama = FakeOllama()
    ollama.ps_body = body

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light() == Light("yellow", "unload failed: GET /api/ps: unreadable body", None)

    run(main)
    assert ollama.unloads() == []


@pytest.mark.td("AS25")
def test_a_model_whose_unload_fails_does_not_keep_the_next_loaded(sdir):
    """Each listed model is tried; the first failure is the light's (#306 F3)."""
    ollama = FakeOllama("a:1b", "b:1b")
    ollama.failing.add("a:1b")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light() == Light(
                "yellow", "unload failed: POST /api/generate for a:1b: HTTP 500", None
            )
            assert ollama.loaded == ["a:1b"]  # b unloaded though a failed

    run(main)
    assert ("/api/generate", {"model": "b:1b", "keep_alive": 0}) in ollama.unloads()


@pytest.mark.td("AS24")
def test_a_400_on_generate_is_a_failure_and_nothing_goes_to_embed(sdir):
    """The one unload form: a 400 is not answered with an `/api/embed` request, which could
    load a model that has gone (#306 F2)."""
    ollama = FakeOllama("nomic-embed-text:latest")
    ollama.generate_status = 400

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light() == Light(
                "yellow",
                "unload failed: POST /api/generate for nomic-embed-text:latest: HTTP 400",
                None,
            )

    run(main)
    assert all(p == "/api/generate" for p, _ in ollama.unloads())


@pytest.mark.td("AS25")
def test_an_encoded_answer_is_refused_unread(sdir):
    """A compressed body could decode far past the limit: refused before it is read, and
    the request asks for the identity encoding (#306 F4)."""
    seen: list[str | None] = []
    read: list[bytes] = []

    class Body:
        async def __aiter__(self) -> AsyncIterator[bytes]:
            read.append(b"x")
            yield b"x"

    def gzipped(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding"))
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=Body())  # type: ignore[arg-type]

    ollama = FakeOllama()
    ollama.handler = gzipped  # type: ignore[method-assign]

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light() == Light(
                "yellow", "unload failed: GET /api/ps: refused Content-Encoding", None
            )

    run(main)
    assert seen and set(seen) == {"identity"}
    assert read == []


@pytest.mark.td("AS25")
def test_an_empty_read_answered_after_the_window_is_not_a_confirmation(sdir):
    """A confirmation read that starts inside the 15 s and answers empty after it is a
    failure, not red at 23 s, and the light says so from the deadline on, while that read
    is still out (#306 F5)."""
    ollama = FakeOllama("llama3:8b")
    ollama.lag = 14  # still listed until the read at about 14 s
    holder: dict[str, Rig] = {}
    pending: list[Light] = []

    def slow_last_read() -> None:
        r = holder.get("r")
        if (
            r is not None
            and ollama.loaded == ["llama3:8b"]
            and ollama._leaving.get("llama3:8b") == 0
        ):
            # This read takes 9 s and answers empty; at 16 s it is still out.
            r.time.now += 2
            pending.append(r.light())
            r.time.now += 7

    ollama.on_ps = slow_last_read

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            holder["r"] = r
            await r.sw.set_offline(None, "ops")
            await r.time.advance(14)
            failed = Light("yellow", "unload failed: not confirmed within 15 s", None)
            assert pending == [failed]
            assert r.light() == failed

    run(main)


@pytest.mark.td("AS25")
def test_a_confirmation_read_still_out_at_the_deadline_is_cut_off(sdir, monkeypatch):
    """A read that never answers is cut off when the window closes (in real time, so the
    window is shortened here), and the failure is `not confirmed`, not the list an
    earlier read gave (#306 F5, self-review)."""
    monkeypatch.setattr(admin_module, "UNLOAD_CONFIRM_S", 0.05)
    monkeypatch.setattr(admin_module, "QUIET_POLL_S", 0.01)  # a next read inside the window
    ollama = FakeOllama("llama3:8b")
    ollama.lag = 1  # the first confirmation read still lists it
    ollama.hang = 3  # the second never answers

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await settle()
            assert ollama.ps_reads() == 2
            await r.time.advance(0.01, step=0.01)
            with anyio.fail_after(5):
                while ollama.ps_reads() < 3 or r.sw._confirm_by is not None:
                    await anyio.sleep(0.01)
            assert r.light() == Light("yellow", "unload failed: not confirmed within 15 s", None)

    run(main)


@pytest.mark.td("AS23")
def test_a_new_offline_period_never_inherits_the_last_ones_confirmation_deadline(sdir):
    """A confirmation read of one period still unwinding after `online` (held in shielded
    cleanup) lends its deadline to no later period: a fresh `offline` past that deadline
    answers `unloading models`, not `not confirmed` (#306 F11)."""
    ollama = FakeOllama("llama3:8b")
    ollama.stuck.add("llama3:8b")
    ollama.hang = 2  # the first confirmation read: held until released
    ollama.release = anyio.Event()

    async def main() -> None:
        release = ollama.release
        assert release is not None
        async with rig(sdir, ollama) as r:
            try:
                await r.sw.set_offline(None, "ops")
                await settle()
                assert ollama.ps_reads() == 2
                assert r.sw._confirm_by is not None
                await r.sw.set_online("ops")
                await settle()
                r.time.now += UNLOAD_CONFIRM_S + 1  # past the old period's deadline
                result = await r.sw.set_offline(None, "ops")
                unloading = Light("yellow", "unloading models", None)
                assert result.light == unloading
                assert r.light() == unloading
            finally:
                release.set()  # a failure still lets the held read, and the rig, end
                await settle()

    run(main)


@pytest.mark.td("AS23")
def test_an_offline_commit_answers_yellow_though_the_node_is_already_empty(sdir):
    """The 200 of a fresh `offline` is yellow (TD §5): its light is read at the commit,
    before the unloader can run, even on a quiet node with nothing loaded, which reaches
    red at once (#306 F8)."""
    ollama = FakeOllama()
    real = admin_module._to_completion

    async def unloader_first(work):  # the commit's task ends; the unloader runs before us
        value = await real(work)
        await settle()
        return value

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(admin_module, "_to_completion", unloader_first)
                result = await r.sw.set_offline(None, "ops")
            assert r.light().light == "red"  # the unloader got there before the reply
            assert result.light == Light("yellow", "unloading models", None)
            again = await r.sw.set_offline(None, "ops")  # unchanged: the light as it is
            assert (again.changed, again.light) == (False, r.light())
            online = await r.sw.set_online("ops")
            assert online.light == Light("green", None, None)

    run(main)


@pytest.mark.td("AS25")
def test_a_failed_recheck_waits_before_its_retry(sdir):
    """A red re-check that fails waits the backoff's first delay before the next call, as
    any failed call does (#306 F6)."""
    ollama = FakeOllama()

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            reads = ollama.ps_reads()
            ollama.ps_status = 500
            await r.time.advance(RECHECK_S - 1)  # the re-check is due 30 s after red
            assert r.light() == Light("yellow", "unload failed: GET /api/ps: HTTP 500", None)
            assert ollama.ps_reads() == reads + 1  # the re-check only: no retry at once
            ollama.ps_status = 200
            await r.time.advance(1)
            assert ollama.ps_reads() > reads + 1
            assert r.light().light == "red"

    run(main)


# --- AS26: the re-check while red -----------------------------------------------------------


@pytest.mark.td("AS26")
def test_a_model_loaded_while_red_is_unloaded_at_the_recheck(sdir):
    ollama = FakeOllama()
    ollama.lag = 2  # still listed for two reads after its unload, so the yellow shows

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            ollama.loaded.append("llama3:8b")  # a local client on Ollama's own port
            reads = ollama.ps_reads()
            await r.time.advance(RECHECK_S - 2)
            assert ollama.ps_reads() == reads  # not yet re-checked
            await r.time.advance(2)
            assert ollama.ps_reads() > reads
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(3)
            assert r.light().light == "red"
            assert ollama.loaded == []
            assert ollama.unloads() == [("/api/generate", {"model": "llama3:8b", "keep_alive": 0})]

    run(main)


@pytest.mark.td("AS26")
def test_a_model_status_lists_while_red_keeps_the_light_yellow_until_the_recheck(sdir):
    """#314: status's own `/api/ps` read lists a model a local client loaded after red. The
    light turns yellow at once and stays so though the client drops the model before the
    re-check: red comes back only after the re-check's empty read and a new GPU reading.
    A red the read did not start under is left alone."""
    ollama = FakeOllama()
    capacity = FakeCapacity(ollama, {"source": "apple-metal"})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            red = r.light()
            assert red.light == "red"
            mark = r.sw.red_mark()
            assert mark is not None
            r.sw.saw_models(object())  # another red than this one
            assert r.light() == red
            r.sw.saw_models(mark)
            assert r.sw.red_mark() is None
            assert r.light() == Light("yellow", "unloading models", None)
            readings = len(capacity.ps_reads_at)
            reads = ollama.ps_reads()
            await r.time.advance(RECHECK_S - 2)  # the client dropped it: the list is empty
            assert r.light() == Light("yellow", "unloading models", None)
            assert ollama.ps_reads() == reads
            await r.time.advance(3)
            assert r.light().light == "red"
            # The re-check's read, then the confirming read and a GPU reading after it.
            assert ollama.ps_reads() >= reads + 2
            assert len(capacity.ps_reads_at) == readings + 1
            assert capacity.ps_reads_at[-1] >= reads + 2
            assert ollama.unloads() == []  # nothing listed, so nothing to unload

    run(main)


@pytest.mark.td("AS26")
def test_a_red_mark_is_of_one_red_only(sdir):
    """`saw_models` drops only the red its mark names: not green, not a failure, and not a
    red of a later period, though it has the same `cleared_at` (#316 self-review 2). The wall
    clock is pinned, so both reds carry one timestamp and only identity tells them apart
    (#316 F4)."""
    ollama = FakeOllama("llama3:8b")
    ollama.stuck.add("llama3:8b")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            r.sw._wall = lambda: 1_800_000_000.0  # one second for every red
            assert r.sw.red_mark() is None  # green
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 2)
            failed = r.light()
            assert failed.reason is not None and failed.reason.startswith("unload failed")
            assert r.sw.red_mark() is None  # a failure is no red
            ollama.stuck.clear()
            await r.time.advance(RECHECK_S)
            first = r.light()
            assert first.light == "red"
            old = r.sw.red_mark()
            await r.sw.set_online("ops")
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            red = r.light()
            assert red == first  # the same light, cleared_at included
            assert r.sw.red_mark() is not old
            r.sw.saw_models(old)  # the earlier period's red
            assert r.light() == red
            assert r.sw.red_mark() is not None

    run(main)


# --- AS27: online during the unload; a stuck slot --------------------------------------------


@pytest.mark.td("AS27")
def test_online_cancels_the_unload_and_loads_nothing(sdir):
    ollama = FakeOllama("llama3:8b")
    ollama.stuck.add("llama3:8b")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light() == Light("yellow", "unloading models", None)
            await r.sw.set_online("ops")
            assert r.light() == Light("green", None, None)
            before = len(ollama.requests)
            await r.time.advance(60)
            assert len(ollama.requests) == before  # the pass ended; nothing more is sent

    run(main)
    assert all(b is not None and b.get("keep_alive") == 0 for _, b in ollama.unloads())


@pytest.mark.td("AS27")
def test_a_stuck_slot_keeps_the_light_yellow_but_the_models_are_unloaded(sdir):
    ollama = FakeOllama("llama3:8b")

    async def main() -> None:
        async with rig(sdir, ollama) as r:
            lease = r.gate.try_acquire("/api/chat", "rq1")
            assert isinstance(lease, Lease)
            lease.stuck()
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light() == Light("yellow", "slot stuck", None)
            assert ollama.loaded == []

    run(main)


# --- AS28: a restart while offline ----------------------------------------------------------


@pytest.mark.td("AS28")
def test_a_restart_while_offline_is_yellow_through_the_quarantine(sdir):
    ollama = FakeOllama("llama3:8b")

    async def first() -> None:
        async with rig(sdir, ollama) as r:
            await r.sw.set_offline("maintenance", "ops")

    run(first)
    ollama.requests.clear()

    async def restarted() -> None:
        async with rig(sdir, ollama, quarantine_over=False) as r:
            assert r.sw.offline
            assert r.light() == Light("yellow", "jobs finishing", None)
            await r.time.advance(DRAIN_S - 1)
            assert r.light() == Light("yellow", "jobs finishing", None)
            assert ollama.ps_reads() == 0  # never red before `/api/ps` is read
            await r.time.advance(2)
            assert r.light().light == "red"
            assert ollama.ps_reads() >= 2

    run(restarted)


# --- AS23: the overseer's round 4 replays on #342's 1e36dbd ------------------------------


@pytest.mark.td("AS23")
def test_listed_memory_no_process_held_is_waited_for_on_its_own_device(sdir):
    """#342 F2: unplaced memory's target is GPU 0's, so a device that appears later (GPU 1)
    can't meet it."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 1000 * MIB
    capacity = FakeCapacity(
        ollama,
        nvidia(device(0, free=2000 * MIB, total=3000 * MIB)),
        nvidia(
            device(0, free=2000 * MIB, total=3000 * MIB),
            device(0, index=1, free=5000 * MIB, total=5000 * MIB),
        ),
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", unseen(800), None)

    run(main)


@pytest.mark.td("AS23")
def test_an_allocation_seen_after_the_empty_list_is_kept_with_nothing_pending(sdir):
    """#342 round 4 F11: with nothing pending, the reading after the empty list shows a on
    GPU 1; a exits with its memory held, and b's release on GPU 0 doesn't prove a's."""
    ollama = FakeOllama()
    ollama.vram["b"] = 1000 * MIB
    capacity = FakeCapacity(
        ollama,
        two_gpus(2000, 0, 4000, 1000),  # after the empty list: a on GPU 1, target 4,800
        two_gpus(2000, 1000, 4000, 0),  # b listed: b on GPU 0, a gone, its memory held
        two_gpus(3000, 0, 4000, 0),  # empty: b's back, a's not
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 3:
            ollama.loaded[:] = ["b"]
        elif len(reads) == 4:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(800, " on device 1"), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_device_whose_share_is_unknown_after_the_empty_list_hides_no_other(sdir):
    """#342 F11: a reading that can't attribute GPU 2 still keeps GPU 1's allocation, so
    GPU 0's met target is no proof."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 1000 * MIB
    third = device(0, index=2, free=5000 * MIB)
    capacity = FakeCapacity(
        ollama,
        nvidia(device(1000 * MIB, free=2000 * MIB), device(0, index=1, free=5000 * MIB), third),
        nvidia(
            device(0, free=3000 * MIB),
            device(1000 * MIB, index=1, free=4000 * MIB),
            device(None, basis="free_only", index=2, free=5000 * MIB),
        ),
        nvidia(device(0, free=3000 * MIB), device(0, index=1, free=4000 * MIB), third),
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            await r.time.advance(120)
            assert r.light() == Light("yellow", not_back(800, " on device 1"), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_model_back_after_a_shrinking_listing_is_measured_again(sdir):
    """#342 F15: [a, b] -> [a] -> [a, b] -> []: the shrunken listing is the reference, so b's
    return (on GPU 1) is measured, and GPU 0's met target is no proof."""
    ollama = FakeOllama("a", "b")
    ollama.vram.update(a=1000 * MIB, b=1000 * MIB)

    def gpus(*figures: tuple[int, int, int]) -> dict:  # (share, free, total) in MiB
        return nvidia(
            *(
                device(u * MIB, index=i, free=f * MIB, total=t * MIB)
                for i, (u, f, t) in enumerate(figures)
            )
        )

    # Every device's memory is free or Ollama's, so none is unplaced (#342 F4).
    capacity = FakeCapacity(
        ollama,
        gpus((2000, 2000, 4000)),  # [a, b], GPU 0 only: target 3,600
        gpus((1000, 3000, 4000), (1000, 4000, 5000)),  # [a, b] again: b's target 4,800
        gpus((0, 4000, 4000), (0, 4500, 5000)),  # empty: GPU 0 met, 500 MiB held on GPU 1
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        ollama._leaving.clear()  # the test sets each listing itself
        if len(reads) == 2:
            ollama.loaded[:] = ["a"]
        elif len(reads) == 3:
            ollama.loaded[:] = ["a", "b"]
        elif len(reads) == 4:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(300, " on device 1"), None)
            assert capacity.ps_reads_at[:3] == [1, 3, 4]

    run(main)


@pytest.mark.td("AS23")
def test_a_listing_answered_at_the_deadline_is_still_measured(sdir):
    """#342 round 4 F17: a confirmation read listing b answers at the window's end; the
    pass fails, but b is measured, so the retry stays yellow while b's memory is held."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=1000 * MIB, b=1000 * MIB)
    capacity = FakeCapacity(
        ollama,
        two_gpus(2000, 1000, 5000, 0),  # a: target 2,800 on GPU 0
        two_gpus(3000, 0, 4000, 1000),  # b, late: a's back; b's target 4,800 on GPU 1
        two_gpus(3000, 0, 4500, 0),  # empty: b gone, 500 MiB still held
    )
    reads: list[int] = []
    clock: list[Time] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b"]
            clock[0].now += UNLOAD_CONFIRM_S  # the answer comes at the deadline
        elif len(reads) == 3:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            clock.append(r.time)
            await r.sw.set_offline(None, "ops")
            await settle()
            late = f"unload failed: still loaded after {UNLOAD_CONFIRM_S:g} s: b"
            assert r.light() == Light("yellow", late, None)
            assert capacity.ps_reads_at[:2] == [1, 2]
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(300, " on device 1"), None)

    run(main)


@pytest.mark.td("AS23")
def test_the_red_recheck_needs_a_release_measured_since_the_last_red(sdir):
    """#342 round 4 F19: after a red, a CPU-only model c is loaded and unloaded; nothing
    was measured since the red, so the re-check stays yellow."""
    ollama = FakeOllama("a")
    ollama.vram["a"] = 1000 * MIB
    capacity = FakeCapacity(ollama, gpu(2000, 1000), gpu(3000, 0), gpu(2000, 0))
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 3:
            ollama.loaded[:] = ["c"]

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light().light == "red"
            await r.time.advance(RECHECK_S + UNLOAD_CONFIRM_S + 1)
            assert ("/api/generate", {"model": "c", "keep_alive": 0}) in ollama.unloads()
            none = f"unload failed: GPU memory not confirmed free: {NO_RELEASE}"
            assert r.light() == Light("yellow", none, None)

    run(main)


@pytest.mark.td("AS23")
def test_one_inconsistent_confirmation_sample_saves_no_target_from_its_device(sdir):
    """#344: on a 2,000 MiB device 0 one sample read 1,800 MiB free plus 800 MiB Ollama's
    share, which no device can hold. It sets no release target there, so later samples
    with both devices free prove the release on device 1 and the light goes red."""
    ollama = FakeOllama("m")
    ollama.vram["m"] = 1000 * MIB

    def pair(free0: int, share0: int, free1: int, share1: int) -> dict:
        return nvidia(
            device(share0 * MIB, free=free0 * MIB, total=2000 * MIB),
            device(share1 * MIB, index=1, free=free1 * MIB),
        )

    capacity = FakeCapacity(
        ollama,
        pair(2000, 0, 2000, 1000),  # the baseline: 2,800 MiB on device 1
        pair(1800, 800, 2000, 0),  # inconsistent on device 0
        pair(2000, 0, 3000, 0),  # then valid proof, both devices free
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light().light == "red"
            assert len(capacity.ps_reads_at) >= 3  # every sample was read

    run(main)


@pytest.mark.td("AS23")
def test_gpu_seen_keeps_a_device_that_exactly_fills_its_total_and_drops_one_over_it():
    """#344: free plus Ollama's share equal to the total is a possible reading and kept;
    one byte over is impossible and saves nothing, while a valid device beside it stays."""
    exact = device(800 * MIB, index=0, free=1200 * MIB, total=2000 * MIB)
    over = device(801 * MIB, index=1, free=1200 * MIB, total=2000 * MIB)
    fine = device(100 * MIB, index=2, free=500 * MIB, total=2000 * MIB)
    seen = admin_module.gpu_seen(nvidia(exact, over, fine))
    assert seen == {
        "GPU-0": (0, 1200 * MIB, 2000 * MIB, 800 * MIB),
        "GPU-2": (2, 500 * MIB, 2000 * MIB, 100 * MIB),
    }


@pytest.mark.td("AS23")
def test_a_single_device_baseline_over_its_total_is_read_again_and_saves_no_target(sdir):
    """#364: on a one-GPU node a pre-unload reading of 1,800 MiB free plus 800 MiB Ollama's
    share on 2,000 MiB is impossible. It is read again, so the target comes from the
    consistent reading after it, a release the later samples can reach, and the light is red."""
    ollama = FakeOllama("m")
    ollama.vram["m"] = 1000 * MIB

    def one(free: int, share: int) -> dict:
        return nvidia(device(share * MIB, free=free * MIB, total=2000 * MIB))

    capacity = FakeCapacity(
        ollama,
        one(1800, 800),  # impossible: would set a 2,440 MiB target no reading can reach
        one(1000, 1000),  # read again: target 1,800 MiB
        one(1900, 0),  # released
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_single_device_baseline_that_stays_over_its_total_fails_until_a_restart(sdir):
    """#364: a one-GPU node reading over its total on every try fails the baseline, as two
    devices do (#342 F26), and a later valid release proves nothing."""
    ollama = FakeOllama("m")
    ollama.vram["m"] = 1000 * MIB

    def one(free: int, share: int) -> dict:
        return nvidia(device(share * MIB, free=free * MIB, total=2000 * MIB))

    capacity = FakeCapacity(
        ollama, one(1800, 800), one(1800, 800), one(1800, 800), one(1000, 1000), one(1900, 0)
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            light = r.light()
            assert light.light == "yellow"
            assert NO_BASELINE in str(light.reason) and OVER in str(light.reason)

    run(main)


@pytest.mark.td("AS23")
def test_a_stacked_target_tells_runners_by_listing_and_keeps_the_fresh_floor():
    """#373: F1 an equal-sized runner with another name adds its own rise; F2 a retry of the
    first listing adds nothing; F3 the merged target never falls below the fresh one."""

    def devs(free: int, held: int) -> dict:
        return {"GPU-0": (0, free, 12000, held)}

    def base(free: int, held: int, name: str, period: int = 0) -> Baseline:
        return gpu_baseline(devs(free, held), held, 1, frozenset({(period, name, held)}))

    # F1: A, then B (600), then C (600): C's rise adds though it matches B's.
    pend = base(3000, 8000, "A")
    assert pend.devices == {"GPU-0": (0, 9400)}
    b = devs(8800, 600)
    pend = pend.merged(base(8800, 600, "B"), b)
    assert pend.devices == {"GPU-0": (0, 9880)}
    c = devs(9800, 600)
    pend = pend.merged(base(9800, 600, "C"), c)
    assert pend.devices == {"GPU-0": (0, 10360)}
    assert gpu_recovered(pend, devs(10100, 0)) is not None

    # F2: the same listing read again in the same period adds nothing.
    first = base(5000, 6000, "A")
    assert first.devices == {"GPU-0": (0, 9800)}
    again = first.merged(base(5000, 6000, "A"), devs(5000, 6000))
    assert again.devices == {"GPU-0": (0, 9800)}
    # ...but the same name and size loaded in a later period is a new runner.
    later = first.merged(base(5000, 6000, "A", period=1), devs(5000, 6000))
    assert later.devices["GPU-0"][1] > 9800

    # F3: a retry of a listing keeps the fresh reading's own target as a floor, so the
    # other program exiting can't turn the light red with 4,200 MiB still held.
    low = gpu_baseline({"GPU-0": (0, 3000, 12000, 6000)}, 6000, 1, frozenset({(0, "A", 6000)}))
    assert low.devices == {"GPU-0": (0, 7800)}
    retry = low.merged(base(6000, 6000, "A"), devs(6000, 6000))
    assert retry.devices == {"GPU-0": (0, 10800)}
    assert gpu_recovered(retry, devs(7800, 0)) is not None
    # B grows to 1,300 MiB: a different size, so a new runner, stacked and capped.
    pend = base(3000, 8000, "A").merged(base(8000, 1000, "B"), devs(8000, 1000))
    assert pend.devices == {"GPU-0": (0, 10200)}
    grown = pend.merged(base(9700, 1300, "B"), devs(9700, 1300))
    assert grown.devices["GPU-0"][1] >= 10740
    assert gpu_recovered(grown, devs(10500, 0)) is not None


@pytest.mark.td("AS23")
def test_a_runner_back_in_a_later_listing_is_a_new_allocation():
    """#373 F1: B leaves a nonempty listing (a CPU-only model stays) and comes back at the
    same size. Its return adds its own rise, so 9,600 MiB free leaves it yellow; an
    uninterrupted reread of the same listing still adds nothing."""

    def devs(free: int, held: int) -> dict:
        return {"GPU-0": (0, free, 12000, held)}

    def base(free: int, held: int, listing: frozenset) -> Baseline:
        return gpu_baseline(devs(free, held), held, 1, listing)

    b = frozenset({(0, "B", 600)})
    pend = base(5000, 5000, frozenset({(0, "A", 5000)}))
    assert pend.devices == {"GPU-0": (0, 9000)}
    pend = pend.merged(base(8000, 600, b), devs(8000, 600))
    assert pend.devices == {"GPU-0": (0, 9480)}
    # An uninterrupted reread adds nothing.
    reread = pend.merged(base(8000, 600, b), devs(8000, 600))
    assert reread.devices == {"GPU-0": (0, 9480)}
    # B leaves, only a CPU-only model stays listed (no VRAM), then B is back.
    pend = pend.merged(base(9000, 0, frozenset()), devs(9000, 0))
    pend = pend.merged(base(8400, 600, b), devs(8400, 600))
    assert pend.devices == {"GPU-0": (0, 9960)}
    assert gpu_recovered(pend, devs(9600, 0)) is not None
    assert gpu_recovered(pend, devs(9960, 0)) is None


@pytest.mark.td("AS23")
def test_a_runner_leaving_and_returning_inside_the_window_is_a_new_allocation(sdir):
    """#373 F1: [b, c] -> [c] -> [b, c] -> []: c, with no VRAM, stays listed, so the shrunken
    listing is read but not measured; b's return adds its own rise all the same (stacked
    9,960 MiB), and red at 9,600 MiB free would leave its 600 MiB held."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB, c=0)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b and c listed: stacked 9,480
        gpu(8400, 600, 12000),  # b back with c: stacked 9,960
        gpu(9600, 0, 12000),  # the empty list, b's memory not back
    )
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if len(reads) == 2:
            ollama.loaded[:] = ["b", "c"]
        elif len(reads) == 3:
            ollama.loaded[:] = ["c"]
        elif len(reads) == 4:
            ollama.loaded[:] = ["b", "c"]
        elif len(reads) == 5:
            ollama.loaded.clear()

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


def _scripted(ollama: FakeOllama, script: dict[int, tuple[int, list[str]]]) -> None:
    """From each `/api/ps` read numbered in `script` on: that status and those models."""
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if (step := script.get(len(reads))) is not None:
            ollama._leaving.clear()
            ollama.ps_status, ollama.loaded[:] = step

    ollama.on_ps = client


@pytest.mark.td("AS23")
def test_an_empty_first_read_on_a_retry_is_a_departure(sdir: Path) -> None:
    """#374: b measured, a failed read, a retry that first lists nothing, then b again: a new
    allocation, so red waits for its rise too."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b: stacked 9,480
        gpu(8400, 600, 12000),  # b back: stacked 9,960
        gpu(9600, 0, 12000),
    )
    _scripted(ollama, {2: (200, ["b"]), 3: (500, []), 4: (200, []), 5: (200, ["b"]), 6: (200, [])})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 2)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_runner_first_listed_with_no_gpu_source_adds_its_rise_when_measured(sdir: Path) -> None:
    """#377: b is listed with no reading that measures it, then measured on a retry:
    its first measured rise is new, not a reread."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        {"source": "none"},
        gpu(8000, 600, 12000),  # b measured: stacked 9,480
        gpu(9300, 0, 12000),
    )
    _scripted(ollama, {2: (200, ["b"]), 3: (503, ["b"]), 4: (200, ["b"])})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 3)
            assert r.light() == Light("yellow", not_back(180, ON_0), None)
            capacity.docs = [gpu(9480, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
@pytest.mark.parametrize(
    ("partial", "back"),
    [(["b", "c"], True), (["c"], False)],
    ids=["b still listed", "b gone"],
)
def test_an_unknown_size_hides_no_other_runners_presence(
    sdir: Path, partial: list[str], back: bool
) -> None:
    """#378: a listing with c's size unknown keeps b if it still names it, so b's share isn't
    counted twice; one without b is b's departure, so its return adds its rise again."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB, c=None)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b: stacked 9,480
        {"source": "none"},  # the listing with c
        gpu(8400, 600, 12000),  # b alone again
        gpu(9600, 0, 12000),
    )
    _scripted(ollama, {2: (200, ["b"]), 3: (200, partial), 4: (200, ["b"]), 5: (200, [])})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 2)
            expected = (
                Light("red", None, r.light().cleared_at)
                if back
                else Light("yellow", not_back(360, ON_0), None)
            )
            assert r.light() == expected

    run(main)


@pytest.mark.td("AS23")
def test_a_dropped_failed_baseline_still_shows_who_left(sdir: Path) -> None:
    """#374: c's baseline fails and its unload is refused, so nothing is kept from it; b was
    still seen to leave, and its return adds its rise."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB, c=100 * MIB)
    ollama.rejecting.add("c")
    unread = {"source": "unavailable", "error": "no probe"}
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b: stacked 9,480
        *[unread] * BASELINE_TRIES,  # c's
        gpu(8400, 600, 12000),  # b back: stacked 9,960
        gpu(9600, 0, 12000),
    )
    _scripted(
        ollama, {2: (200, ["b"]), 3: (500, []), 4: (200, ["c"]), 5: (200, ["b"]), 6: (200, [])}
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 8)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_runner_the_window_could_not_measure_is_measured_at_its_next_read(sdir: Path) -> None:
    """#377: b is listed with no GPU source, then listed again with one: measured then, though
    the window saw it before."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        {"source": "none"},
        gpu(8000, 600, 12000),  # b measured: stacked 9,480
        gpu(9000, 0, 12000),
    )
    _scripted(ollama, {2: (200, ["b"]), 4: (200, [])})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(480, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_a_listing_with_nothing_on_the_gpu_reads_no_runner_again(sdir: Path) -> None:
    """A share read with a CPU-only listing is a runner loaded after that read, not a listed
    one again, so it adds its whole rise."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB, d=0)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b: stacked 9,480
        gpu(8400, 600, 12000),  # d listed, another 600 MiB share: stacked 9,960
        gpu(9600, 0, 12000),
    )
    _scripted(ollama, {2: (200, ["b"]), 3: (200, ["d"]), 4: (200, [])})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)

    run(main)


@pytest.mark.td("AS23")
def test_an_unknown_size_keeps_no_credit_for_its_own_name(sdir: Path) -> None:
    """#650 F1: a listing gives b no size, so the b listed after it may be a replacement: its
    rise adds, and red waits for it."""
    ollama = FakeOllama("a")
    ollama.vram.update(a=5000 * MIB, b=600 * MIB)
    capacity = FakeCapacity(
        ollama,
        gpu(5000, 5000, 12000),  # a's baseline: 9,000 MiB
        gpu(8000, 600, 12000),  # b: stacked 9,480
        {"source": "none"},  # the listing with b's size unknown
        gpu(8400, 600, 12000),  # the replacement: stacked 9,960
        gpu(9600, 0, 12000),
    )
    script: dict[int, tuple[list[str], int | None]] = {
        2: (["b"], 600 * MIB),
        3: (["b"], None),
        4: (["b"], 600 * MIB),
        5: ([], 600 * MIB),
    }
    reads: list[int] = []

    def client() -> None:
        reads.append(1)
        if (step := script.get(len(reads))) is not None:
            ollama._leaving.clear()
            ollama.loaded[:], ollama.vram["b"] = step

    ollama.on_ps = client

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 2)
            assert r.light() == Light("yellow", not_back(360, ON_0), None)
            capacity.docs = [gpu(9960, 0, 12000)]
            await r.time.advance(60)
            assert r.light().light == "red"

    run(main)
