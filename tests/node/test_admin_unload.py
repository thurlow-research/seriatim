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
    UNLOAD_CONFIRM_S,
    AdminSwitch,
    Baseline,
    Light,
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
            return httpx.Response(200, json={"models": [{"name": n} for n in self.loaded]})
        assert body is not None
        name = str(body["model"])
        if request.url.path == "/api/generate":
            if name in self.embedding and "prompt" in body:
                return httpx.Response(400, json={"error": "does not support generate"})
            if name in self.failing:
                return httpx.Response(500, json={"error": "boom"})
            if self.generate_status != 200:
                return httpx.Response(self.generate_status, json={"error": "boom"})
        if name not in self.stuck:
            self._leaving[name] = self.lag
        return httpx.Response(200, json={"done": True})

    async def ahandler(self, request: httpx.Request) -> httpx.Response:
        """The transport's handler: `hang` holds the `/api/ps` reads from that number on
        until the test ends, as a stalled Ollama does."""
        reads = self.ps_reads() + (request.url.path == "/api/ps")
        if self.hang is not None and request.url.path == "/api/ps" and reads >= self.hang:
            self.requests.append((request.method, request.url.path, None))
            if self.release is not None:
                # Held past a cancel until released, as a response's shielded cleanup can be
                # (#306 F11).
                with anyio.CancelScope(shield=True):
                    await self.release.wait()
                self.hang = None
                return httpx.Response(200, json={"models": [{"name": n} for n in self.loaded]})
            await anyio.Event().wait()
        return self.handler(request)

    def unloads(self) -> list[tuple[str, dict[str, object] | None]]:
        return [(p, b) for m, p, b in self.requests if m == "POST"]

    def ps_reads(self) -> int:
        return sum(1 for m, p, _ in self.requests if (m, p) == ("GET", "/api/ps"))


MIB = 1 << 20


def device(
    used: int | None, basis: str = "free_plus_ollama", index: int = 0, free: int = 1000 * MIB
) -> dict:
    return {
        "index": index,
        "uuid": f"GPU-{index}",
        "basis": basis,
        "free_bytes": free,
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


# --- AS23: red needs the GPU confirmed free (#306 F13) ------------------------------------


@pytest.mark.td("AS23")
def test_an_empty_list_while_vram_is_still_held_stays_yellow_until_a_reading_shows_it_free(sdir):
    ollama = FakeOllama("llama3:8b")
    before = nvidia(device(0), device(512 * MIB, index=1))
    # The runner has exited: Ollama's share reads 0, but the memory is not back yet (R1).
    held = nvidia(device(0), device(0, index=1, free=1000 * MIB + 409 * MIB))
    back = nvidia(device(0), device(0, index=1, free=1000 * MIB + 410 * MIB))
    capacity = FakeCapacity(ollama, before, held, held, back)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await settle()
            assert ollama.loaded == []  # Ollama's list is empty, its memory not yet back
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(1)
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(1)
            red = r.light()
            assert (red.light, red.reason) == ("red", None)
            # The baseline before the unload, then each reading after an empty read.
            assert len(capacity.ps_reads_at) == 4
            assert capacity.ps_reads_at[0] == 1  # the list read, before any unload
            assert ollama.unloads() and capacity.ps_reads_at[1] >= 2
            assert capacity.ps_reads_at[1:] == sorted(set(capacity.ps_reads_at[1:]))

    run(main)


@pytest.mark.td("AS23")
@pytest.mark.parametrize(
    ("doc", "why"),
    [
        (nvidia(device(512 * MIB)), "410 MiB of Ollama's memory not yet back on device 0"),
        (nvidia(device(1)), "1 MiB of Ollama's memory not yet back on device 0"),
        (nvidia(device(0, "free_plus_ps")), "Ollama's share of device 0 unknown"),
        (nvidia(device(None, "free_only")), "Ollama's share of device 0 unknown"),
        (nvidia(device(0), transition=True), "GPU memory changing"),
        (nvidia(), "no device measured"),
        (
            {"source": "unavailable", "error": "capacity probe timed out"},
            "capacity probe timed out",
        ),
        (RuntimeError("boom"), "capacity probe failed: RuntimeError"),
    ],
)
def test_no_evidence_of_free_gpu_memory_is_never_red(sdir, caplog, doc, why):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, doc)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S - 1)
            assert r.light() == Light("yellow", "unloading models", None)
            await r.time.advance(2)
            reason = f"unload failed: GPU memory not confirmed free: {why}"
            assert r.light() == Light("yellow", reason, None)
            await r.time.advance(120)  # retried with the backoff, never red
            assert r.light() == Light("yellow", reason, None)

    with caplog.at_level(logging.WARNING, logger=admin_module.log.name):
        run(main)
    assert [m for m in caplog.messages if "GPU memory" in m] == [reason_line(why)]


def reason_line(why: str) -> str:
    return f"unload failed: GPU memory not confirmed free: {why}"


@pytest.mark.td("AS23")
@pytest.mark.parametrize("source", ["apple-metal", "none"])
def test_unified_memory_or_no_gpu_probe_is_red_with_the_empty_list(sdir, source):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, {"source": source, "devices": []})

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            assert capacity.ps_reads_at == [1]  # the baseline only: nothing to wait for

    run(main)


@pytest.mark.td("AS23")
def test_a_gpu_reading_answered_after_the_window_confirms_nothing(sdir):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, nvidia(device(0)))
    rigs: list[Rig] = []

    async def late() -> None:
        if len(capacity.ps_reads_at) > 1:  # not the baseline
            rigs[0].time.now += UNLOAD_CONFIRM_S  # the measurement outlasts the window

    capacity.before = late

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            rigs.append(r)
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light() == Light("yellow", "unload failed: not confirmed within 15 s", None)

    run(main)


def test_gpu_held_names_an_unknown_source_and_a_device_list_that_is_not_one():
    assert gpu_held({"source": "other"}) == "GPU memory not confirmed free: capacity source 'other'"
    assert gpu_held({"source": "nvidia-smi", "devices": None}) == (
        "GPU memory not confirmed free: no device measured"
    )
    assert gpu_held(nvidia(device(0), device(0, index=1))) is None
    assert gpu_held(nvidia(device((3 << 20) + 1))) == (
        "GPU memory not confirmed free: Ollama holds 4 MiB on device 0"
    )


def test_the_release_is_measured_against_the_baseline_by_device_uuid():
    base = gpu_baseline(nvidia(device(100 * MIB), device(10 * MIB, index=1)))
    assert base == Baseline(
        {"GPU-0": (0, 1000 * MIB, 100 * MIB), "GPU-1": (1, 1000 * MIB, 10 * MIB)}
    )
    up = 1000 * MIB + 80 * MIB
    assert (
        gpu_recovered(base, nvidia(device(0, free=up), device(0, index=1, free=1008 * MIB))) is None
    )
    assert gpu_recovered(base, nvidia(device(0, free=up - 1), device(0, index=1, free=up))) == (
        "GPU memory not confirmed free: 1 MiB of Ollama's memory not yet back on device 0"
    )
    assert gpu_recovered(base, nvidia(device(0, free=up))) == (
        "GPU memory not confirmed free: device 1 not measured"
    )
    assert gpu_recovered(base, nvidia(device(0, free=up), transition=True)) == (
        "GPU memory not confirmed free: GPU memory changing"
    )
    assert gpu_baseline({"source": "apple-metal"}) == Baseline()
    assert gpu_recovered(Baseline(), {}) is None
    bad = dict(device(0), uuid=None)
    assert (
        gpu_baseline(nvidia(bad)).error
        == "GPU memory not confirmed free: device 0 has no free_bytes, uuid or index"
    )
    assert gpu_baseline(nvidia(dict(device(0), free_bytes=None))).error is not None
    assert gpu_baseline(nvidia(dict(device(0), index=None))).error is not None
    assert gpu_baseline({"source": "unavailable", "error": "x"}) == Baseline(
        error="GPU memory not confirmed free: x"
    )


@pytest.mark.td("AS23")
def test_a_retry_after_the_models_are_gone_still_needs_the_baseline(sdir):
    """The first pass fails (a model listed past 15 s); the retry's first read lists nothing,
    and with Ollama's share at 0 only the stored baseline keeps the light from red (#306 F13)."""
    ollama = FakeOllama("llama3:8b")
    ollama.stuck.add("llama3:8b")
    held = nvidia(device(0))  # share 0, free not risen
    capacity = FakeCapacity(ollama, nvidia(device(512 * MIB)), held)

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light().reason == "unload failed: still loaded after 15 s: llama3:8b"
            ollama.loaded.clear()  # it leaves before the retry, which lists nothing
            await r.time.advance(60)
            why = "410 MiB of Ollama's memory not yet back on device 0"
            assert r.light() == Light(
                "yellow", f"unload failed: GPU memory not confirmed free: {why}", None
            )
            capacity.docs = [nvidia(device(0, free=1000 * MIB + 410 * MIB))]
            await r.time.advance(UNLOAD_CONFIRM_S + 30)
            assert r.light().light == "red"
            assert capacity.ps_reads_at[0] == 1  # one baseline, before the first unload

    run(main)


@pytest.mark.td("AS23")
def test_a_gpu_reading_before_a_read_that_ends_past_the_window_is_not_the_reason(sdir):
    """The GPU reading after the first empty read shows memory held; the next `/api/ps` read
    ends past the deadline. That read confirms nothing, and the earlier reading is not
    reported as the cause: the reason is the window's own (self-review R3)."""
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, nvidia(device(512 * MIB)), nvidia(device(0)))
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


@pytest.mark.td("AS23")
def test_a_failed_baseline_stays_yellow_across_periods_though_later_readings_are_good(sdir):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, RuntimeError("boom"), nvidia(device(0, free=2000 * MIB)))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 120)
            why = "GPU memory not confirmed free: capacity probe failed: RuntimeError"
            assert r.light() == Light("yellow", f"unload failed: {why}", None)
            assert capacity.ps_reads_at == [1]  # nothing after it can prove the release
            # Going online and offline again doesn't drop it: only a restart does (F1).
            await r.sw.set_online("ops")
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)
            assert r.light() == Light("yellow", f"unload failed: {why}", None)

    run(main)


@pytest.mark.td("AS23")
def test_a_model_found_while_red_takes_a_new_baseline(sdir):
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, nvidia(device(0)))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            capacity.docs = [nvidia(device(256 * MIB)), nvidia(device(0))]
            ollama.loaded.append("qwen3:14b")
            await r.time.advance(RECHECK_S + UNLOAD_CONFIRM_S + 1)
            why = "205 MiB of Ollama's memory not yet back on device 0"
            assert r.light() == Light(
                "yellow", f"unload failed: GPU memory not confirmed free: {why}", None
            )

    run(main)


@pytest.mark.td("AS23")
def test_online_and_offline_again_while_the_memory_is_freed_is_still_not_red(sdir):
    """A pending baseline outlives its period (self-review F1): the next period's first read
    lists nothing, Ollama's share reads 0, yet the memory is not back, so it stays yellow."""
    ollama = FakeOllama("llama3:8b")
    capacity = FakeCapacity(ollama, nvidia(device(512 * MIB)), nvidia(device(0)))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            await r.sw.set_online("ops")
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            assert r.light() == Light("yellow", "unloading models", None)
            capacity.docs = [nvidia(device(0, free=1000 * MIB + 410 * MIB))]
            await r.time.advance(1)
            assert r.light().light == "red"
            # Proved, it is consumed: the next period with nothing listed reads the share.
            capacity.docs = [nvidia(device(0))]
            await r.sw.set_online("ops")
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"

    run(main)


@pytest.mark.td("AS23")
def test_a_model_found_while_red_that_leaves_before_the_unload_still_needs_its_release(sdir):
    """The red re-check measures the GPU when it lists a model (self-review F2), so a model
    that leaves on its own before the next read is still waited for."""
    ollama = FakeOllama()
    capacity = FakeCapacity(ollama, nvidia(device(0)))

    def gone() -> None:
        if ollama.ps_reads() == 4:  # the read after the re-check (#3)
            ollama.loaded.clear()

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(1)
            assert r.light().light == "red"
            capacity.docs = [nvidia(device(256 * MIB)), nvidia(device(0))]
            ollama.loaded.append("qwen3:14b")
            ollama.on_ps = gone
            await r.time.advance(RECHECK_S + 2)
            assert ollama.unloads() == []  # it left before any unload of ours
            assert r.light() == Light("yellow", "unloading models", None)

    run(main)


def test_a_new_model_merges_the_higher_target_per_device():
    old = Baseline({"GPU-0": (0, 1000, 100)}, names=frozenset({"a"}))
    new = Baseline({"GPU-0": (0, 900, 100), "GPU-1": (1, 50, 0)}, names=frozenset({"b"}))
    assert old.merged(new) == Baseline(
        {"GPU-0": (0, 1000, 100), "GPU-1": (1, 50, 0)}, names=frozenset({"a", "b"})
    )
    assert Baseline({"GPU-0": (0, 0, 0)}).merged(Baseline({"GPU-0": (0, 1, 0)})).devices == {
        "GPU-0": (0, 1, 0)
    }
    assert old.merged(Baseline(error="x")).error == "x"
    assert Baseline(error="y").merged(new).error == "y"
    assert Baseline().merged(new).devices == new.devices
    assert old.merged(Baseline()).devices == old.devices


@pytest.mark.parametrize(
    ("doc", "why"),
    [
        (nvidia(device(0, "free_plus_ps")), "Ollama's share of device 0 unknown"),
        (nvidia(device(None, "free_only")), "Ollama's share of device 0 unknown"),
        ({"source": "apple-metal"}, None),
        ({"source": "none"}, None),
        (nvidia(device(0), transition=True), "GPU memory changing"),
    ],
)
def test_gpu_held_needs_ollamas_own_share_at_zero(doc, why):
    expected = None if why is None else f"GPU memory not confirmed free: {why}"
    assert gpu_held(doc) == expected


@pytest.mark.td("AS23")
def test_a_model_listed_again_in_a_later_period_is_measured_again(sdir):
    """A pending baseline whose models are all listed again is replaced by a new reading
    (second self-review 1): the old target, outrun while online, proves nothing now."""
    ollama = FakeOllama("x")
    capacity = FakeCapacity(
        ollama, nvidia(device(1000 * MIB, free=100 * MIB)), nvidia(device(0, free=100 * MIB))
    )

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(2)
            await r.sw.set_online("ops")
            ollama.loaded.append("x")  # reloaded; another program freed 850 MiB meanwhile
            capacity.docs = [
                nvidia(device(1000 * MIB, free=950 * MIB)),
                nvidia(device(0, free=950 * MIB)),
            ]
            await r.sw.set_offline(None, "ops")
            await r.time.advance(3)
            assert r.light() == Light("yellow", "unloading models", None)
            assert len(capacity.ps_reads_at) >= 3  # period 2's listing read took a reading

    run(main)


@pytest.mark.td("AS23")
def test_a_model_left_while_another_is_listed_keeps_its_higher_target(sdir):
    """A pending model that has left may still be freeing, so a new reading merges in and
    the higher target stands (F2)."""
    ollama = FakeOllama("a")
    ollama.stuck.add("a")
    capacity = FakeCapacity(ollama, nvidia(device(512 * MIB)))

    async def main() -> None:
        async with rig(sdir, ollama, capacity=capacity) as r:
            await r.sw.set_offline(None, "ops")
            await r.time.advance(UNLOAD_CONFIRM_S + 1)  # `a` stays listed: a failure
            ollama.stuck.clear()
            ollama.loaded[:] = ["b"]  # `a` left on its own; `b` was loaded
            # `b`'s reading: free 1000, share 10 MiB; then free meets `b`'s target only.
            capacity.docs = [nvidia(device(10 * MIB)), nvidia(device(0, free=1100 * MIB))]
            await r.time.advance(60)
            why = "310 MiB of Ollama's memory not yet back on device 0"
            assert r.light() == Light(
                "yellow", f"unload failed: GPU memory not confirmed free: {why}", None
            )

    run(main)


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
