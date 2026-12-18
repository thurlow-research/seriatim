"""`online`'s GPU report (TD-slice-4c §2.5, S4c-3b, #134): the 200 carries `gpu` from a
capacity measurement started after the commit point, or `gpu: null` with `gpu_error`, and a
`WARNING` names each device whose other programs use above the configured share of it. AS29
(completed here; S4c-3a tested the sampler's half) and AS34's share part."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import anyio
import anyio.to_thread
import httpx
import pytest
from harness import (
    PROBES,
    WAIT_S,
    log_lines,
    make_settings,
    other_used,
    passing_monitor,
    probe_case,
    ready_gate,
    sampler_for,
    status,
    wait_for,
)

from seriatim_node import state
from seriatim_node.admin import AdminSwitch
from seriatim_node.app import RequestLog, create_app
from seriatim_node.capacity import (
    GRACE_S,
    NO_PROBE,
    TIMED_OUT,
    CapacitySampler,
    Context,
    Device,
    Measured,
    gpu_view,
    over_share,
)
from seriatim_node.config import Settings

OFFLINE = "/seriatim/admin/offline"
ONLINE = "/seriatim/admin/online"
STATUS = "/seriatim/status"


def events(text: str, name: str) -> list[dict[str, Any]]:
    """The captured lines whose `event` is `name`."""
    docs = [json.loads(line) for line in text.splitlines() if line.startswith('{"ts"')]
    return [d for d in docs if d["event"] == name]


def post(car: Any, path: str, body: bytes = b"") -> httpx.Response:
    return httpx.post(car.url + path, content=body, timeout=3 * WAIT_S)


def device(index: int, total: int, used: int, ollama: int | None) -> Device:
    return Device(
        index=index,
        uuid=f"GPU-{index}",
        name="test",
        total_bytes=total,
        used_bytes=used,
        free_bytes=total - used,
        ollama_used_bytes=ollama,
        usable_bytes=total - used + (ollama or 0),
        basis="free_plus_ollama" if ollama is not None else "free_only",
    )


# Other programs: device 0 uses 200 of 1000 (20 %), device 1 exactly 100 of 1000 (10 %, not
# above the default share), device 2 is unattributed (null).
DEVICES = (device(0, 1000, 500, 300), device(1, 1000, 150, 50), device(2, 1000, 400, None))


class Probe:
    """A measurement that counts its starts and, while `hold` is clear, blocks until it is
    set (at most `hold_s`), then reports `devices` on NVIDIA."""

    def __init__(self, devices: tuple[Device, ...] = DEVICES, hold_s: float = WAIT_S) -> None:
        self.devices = devices
        self.hold_s = hold_s
        self.starts = 0
        self.started = threading.Event()
        self.hold = threading.Event()
        self.hold.set()

    def __call__(self, deadline: float) -> Measured:
        self.starts += 1
        self.started.set()
        self.hold.wait(self.hold_s)
        return Measured(
            "nvidia-smi", usable_bytes=900, basis="free_plus_ollama", devices=self.devices
        )


class TimedSampler(CapacitySampler):
    """A sampler that records how long each `fresh()` call took, so a probe-deadline check
    is anchored to the probe's own wait: neither the state write before it nor the HTTP
    round trip after it counts (#303)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fresh_took: list[float] = []

    async def fresh(self) -> dict[str, object]:
        begun = time.monotonic()
        try:
            return await super().fresh()
        finally:
            self.fresh_took.append(time.monotonic() - begun)


def counted(probe: Probe):
    def build(settings: Settings) -> CapacitySampler:
        log = RequestLog(settings.log_level, settings.id)
        return TimedSampler(probe, Context(), log, timeout_s=settings.capacity_probe_timeout_s)

    return build


# --- gpu_view and over_share -------------------------------------------------------------


@pytest.mark.td("AS29")
def test_gpu_view_takes_each_devices_figures_and_the_samples_time():
    doc = {
        "source": "nvidia-smi",
        "devices": [
            {"index": 0, "total_bytes": 1000, "other_used_bytes": 200, "used_bytes": 500},
            {"index": 3, "total_bytes": 2000, "other_used_bytes": None, "used_bytes": 7},
        ],
        "measured_at": "2026-12-15T06:00:00.000Z",
    }
    assert gpu_view(doc) == (
        {
            "devices": [
                {"index": 0, "other_used_bytes": 200, "total_bytes": 1000},
                {"index": 3, "other_used_bytes": None, "total_bytes": 2000},
            ],
            "measured_at": "2026-12-15T06:00:00.000Z",
        },
        None,
    )


@pytest.mark.td("AS29")
def test_gpu_view_of_apple_a_failure_and_no_probe():
    at = "2026-12-15T06:00:00.000Z"
    assert gpu_view({"source": "apple-metal", "devices": [], "measured_at": at}) == (
        {"devices": [], "measured_at": at},
        None,
    )
    failed = {"source": "unavailable", "devices": [], "measured_at": at, "error": "boom"}
    assert gpu_view(failed) == (None, "boom")
    assert gpu_view({"source": "none", "devices": [], "measured_at": at}) == (None, NO_PROBE)


@pytest.mark.td("AS29")
def test_over_share_is_strictly_above_and_skips_unknown_figures():
    rows = [
        {"index": 0, "other_used_bytes": 101, "total_bytes": 1000},
        {"index": 1, "other_used_bytes": 100, "total_bytes": 1000},
        {"index": 2, "other_used_bytes": None, "total_bytes": 1000},
        {"index": 3, "other_used_bytes": 0, "total_bytes": 1000},
    ]
    gpu = {"devices": rows, "measured_at": "x"}
    assert [d["index"] for d in over_share(gpu, 0.10)] == [0]
    assert [d["index"] for d in over_share(gpu, 0.0)] == [0, 1]
    assert over_share(gpu, 1.0) == []
    assert over_share(None, 0.0) == []


@pytest.mark.td("AS29")
def test_over_share_does_not_warn_at_an_exact_decimal_tie():
    # 0.575 * 12,280 MiB is exactly 7,061 MiB, but the float product is 7403995135.999999:
    # a device at the cutoff is not above it, and one byte more is.
    mib = 1024 * 1024
    total = 12_280 * mib
    at = {"index": 0, "other_used_bytes": 7_061 * mib, "total_bytes": total}
    above = {"index": 1, "other_used_bytes": 7_061 * mib + 1, "total_bytes": total}
    assert 0.575 * total < 7_061 * mib  # the rounding this test guards against
    gpu = {"devices": [at, above], "measured_at": "x"}
    assert [d["index"] for d in over_share(gpu, 0.575)] == [1]


# --- the route -----------------------------------------------------------------------------


@pytest.mark.td("AS29")
@pytest.mark.parametrize(
    ("file", "name"),
    [("nvidia_a1.json", "two-devices-largest-24g"), ("nvidia_a1.json", "idle-24g")],
)
def test_online_reports_each_devices_other_programs_memory(
    file, name, fake_ollama, sidecar, contract_schemas
):
    """Per device `{index, other_used_bytes, total_bytes}` from the replayed probe, by
    §2.5's rule (null where attribution is unavailable), with the sample's `measured_at`."""
    recorded = probe_case(file, name)
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        capacity=lambda s: sampler_for(s, recorded),
        ollama_service=recorded["settings"]["ollama_service"],
    )
    resp = post(car, ONLINE)
    assert resp.status_code == 200
    doc = resp.json()
    contract_schemas["OnlineResult"].validate(doc)
    cases = json.loads((PROBES / file).read_text(encoding="utf-8"))["cases"]
    expected = cases[name]["expected"]["devices"]
    assert doc["gpu"]["devices"] == [
        {"index": d["index"], "other_used_bytes": other_used(d), "total_bytes": d["total_bytes"]}
        for d in expected
    ]
    assert "gpu_error" not in doc and doc["offline"] is False
    # A later `get()` within 5 s returns `fresh`'s sample (its cache rules are unchanged).
    capacity = httpx.get(car.url + STATUS, timeout=WAIT_S).json()["capacity"]
    assert capacity["measured_at"] == doc["gpu"]["measured_at"]


@pytest.mark.td("AS29")
@pytest.mark.parametrize(
    ("file", "name", "gpu", "error"),
    [
        ("apple.json", "metal-wired-unset-128g", "empty", None),
        ("failure.json", "inventory-exits-non-zero", None, "probe"),
        ("none.json", "no-nvidia-smi-linux", None, NO_PROBE),
    ],
)
def test_online_on_apple_a_failed_probe_and_no_probe(
    file, name, gpu, error, fake_ollama, sidecar, contract_schemas
):
    """Apple → `gpu.devices` empty; a failed probe → `gpu: null` with the report's error; no
    capacity probe → `gpu: null` with `gpu_error`. The node goes online either way."""
    recorded = probe_case(file, name)
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        capacity=lambda s: sampler_for(s, recorded),
        ollama_service=recorded["settings"]["ollama_service"],
    )
    assert post(car, OFFLINE).status_code == 200
    resp = post(car, ONLINE)
    assert resp.status_code == 200
    doc = resp.json()
    contract_schemas["OnlineResult"].validate(doc)
    assert doc["offline"] is False and car.app.admin.state.offline is False
    if gpu == "empty":
        assert doc["gpu"]["devices"] == [] and "gpu_error" not in doc
        return
    assert doc["gpu"] is None
    if error == "probe":
        capacity = httpx.get(car.url + STATUS, timeout=WAIT_S).json()["capacity"]
        assert capacity["source"] == "unavailable"
        assert doc["gpu_error"] == capacity["error"]
    else:
        assert doc["gpu_error"] == error


@pytest.mark.td("AS23")
def test_the_running_apps_unloader_waits_for_its_own_sampler_to_show_the_gpu_free(
    fake_ollama, sidecar
):
    """The lifespan gives the switch the app's sampler (#306 F13, self-review R2): with
    `/api/ps` empty and an NVIDIA probe that can't attribute device 2's memory, the light
    stays yellow once the unloader has read the GPU (#310), where a switch left without a
    sampler would be red at once."""
    empty = status(200, b'{"models":[]}', [(b"content-type", b"application/json")])
    fake_ollama.script("GET", "/api/ps", empty)
    probe = Probe()  # device 0: Ollama holds 300 bytes
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], capacity=counted(probe))
    car.app.admin.unified_memory = False  # as on Linux, whatever the host
    assert post(car, OFFLINE).status_code == 200
    wait_for(lambda: probe.starts >= 1)  # read after an empty list
    why = "unload failed: GPU memory not confirmed free: Ollama's share of device 2 unknown"
    wait_for(lambda: car.app.admin.light().reason == why)
    doc = httpx.get(car.url + STATUS, timeout=WAIT_S).json()["admin_state"]
    assert (doc["light"], doc["light_reason"]) == ("yellow", why)


@pytest.mark.td("AS29")
def test_online_measures_after_the_commit_though_status_just_cached_a_sample(
    fake_ollama, sidecar, contract_schemas
):
    """A status read caches a sample; `online` then starts a new probe and reports it, and a
    no-op `online` does too. The state is committed while the probe runs: only the 200
    waits. `offline` measures nothing and carries no `gpu`."""
    probe = Probe()
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], capacity=counted(probe))
    off = post(car, OFFLINE, b'{"reason":"hand-over"}')
    assert off.status_code == 200 and "gpu" not in off.json() and "gpu_error" not in off.json()
    assert probe.starts == 0
    httpx.get(car.url + STATUS, timeout=WAIT_S)
    assert probe.starts == 1  # an unexpired cached document from before the commit
    probe.hold.clear()
    probe.started.clear()
    answers: list[httpx.Response] = []
    caller = threading.Thread(target=lambda: answers.append(post(car, ONLINE)))
    caller.start()
    assert probe.started.wait(WAIT_S)
    assert probe.starts == 2
    assert car.app.admin.state.offline is False  # committed before the probe ends
    assert answers == []  # the 200 waits for it
    probe.hold.set()
    caller.join(WAIT_S)
    (resp,) = answers
    assert resp.status_code == 200
    contract_schemas["OnlineResult"].validate(resp.json())
    assert resp.json()["gpu"]["devices"][0] == {
        "index": 0,
        "other_used_bytes": 200,
        "total_bytes": 1000,
    }
    again = post(car, ONLINE)  # a no-op `online` also reports a fresh sample
    assert again.status_code == 200 and again.json()["revision"] == resp.json()["revision"]
    assert probe.starts == 3
    contract_schemas["OnlineResult"].validate(again.json())


@pytest.mark.td("AS29")
def test_online_answers_gpu_null_when_its_probe_times_out(fake_ollama, sidecar, contract_schemas):
    """A probe that passes its give-up instant: `gpu: null` with `capacity probe timed out`,
    the probe's wait within `timeout_s + GRACE_S` (timed around `fresh()` alone, so a slow
    state write or HTTP round trip can't fail it, #303), and the node is online. The next
    `online` finds the thread held: `gpu: null` again, with no second probe."""
    probe = Probe(hold_s=6 * WAIT_S)  # held well past both calls
    probe.hold.clear()
    timeout_s = 0.2
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        capacity=counted(probe),
        capacity_probe_timeout_s=timeout_s,
    )
    try:
        assert post(car, OFFLINE).status_code == 200
        resp = post(car, ONLINE)
        assert resp.status_code == 200
        doc = resp.json()
        contract_schemas["OnlineResult"].validate(doc)
        assert (doc["gpu"], doc["gpu_error"], doc["offline"]) == (None, TIMED_OUT, False)
        sampler = car.app.capacity
        assert isinstance(sampler, TimedSampler)
        (took,) = sampler.fresh_took  # the one `fresh()` this `online` awaited
        assert probe.started.is_set()
        # it waited for the deadline (0.05 s covers a coarse monotonic tick), and no longer
        # than its give-up instant plus 1 s of scheduling margin
        assert timeout_s - 0.05 <= took < timeout_s + GRACE_S + 1.0
        held = post(car, ONLINE).json()
        assert (held["gpu"], held["gpu_error"]) == (None, TIMED_OUT)
        assert probe.starts == 1
        assert len(sampler.fresh_took) == 2 and sampler.fresh_took[1] < 1.0  # held: at once
    finally:
        probe.hold.set()


@pytest.mark.td("AS29")
@pytest.mark.td("AS34")
@pytest.mark.parametrize(("share", "warned"), [(None, [0]), (0.25, []), (0.0, [0, 1])])
def test_online_warns_of_a_device_above_the_share(share, warned, fake_ollama, sidecar, capsys):
    """A `WARNING` per device whose other programs use above `other_use_warn_share` of it
    (default 0.10): strictly above, never for a null figure; health is unchanged."""
    probe = Probe()
    kw = {} if share is None else {"other_use_warn_share": share}
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], capacity=counted(probe), **kw)
    health = car.url + "/seriatim/health"
    before = httpx.get(health, timeout=WAIT_S).json()
    capsys.readouterr()
    assert post(car, ONLINE).status_code == 200
    assert httpx.get(health, timeout=WAIT_S).json() == before  # health is unchanged
    assert post(car, OFFLINE).status_code == 200  # offline never warns: it measures nothing
    lines = events(capsys.readouterr().out, "gpu_other_use")
    assert [d["index"] for d in lines] == warned
    assert all(d["level"] == "WARNING" for d in lines)
    expected_share = 0.10 if share is None else share
    for d in lines:
        row = DEVICES[d["index"]]
        assert (d["other_used_bytes"], d["total_bytes"], d["share"]) == (
            row.other_used_bytes,
            row.total_bytes,
            expected_share,
        )


@pytest.mark.td("AS29")
@pytest.mark.td("AS33")
@pytest.mark.parametrize("log_fails", [False, True], ids=["logged", "log-write-fails"])
def test_an_online_cancelled_while_its_probe_runs_logs_one_line(
    tmp_path, capsys, monkeypatch, log_fails
):
    """`online` has committed before it awaits the probe, so a request cancelled then
    (`Task.cancel()`, as a shutdown does) writes its one `cancelled` line and no answer, and
    the node stays online. A `cancelled` line that fails to write (a closed stdout) is
    dropped: the task still ends cancelled, not with the write's error (#301 F3)."""
    if log_fails:
        real_emit = RequestLog.emit
        tried: list[object] = []

        def emit(self, *, level="INFO", **fields):  # type: ignore[no-untyped-def]
            if fields.get("outcome") == "cancelled":
                tried.append(fields["request_id"])
                raise BrokenPipeError("stdout closed")
            real_emit(self, level=level, **fields)

        monkeypatch.setattr(RequestLog, "emit", emit)
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    switch = AdminSwitch(directory, test_mode=True)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    probe = Probe()
    probe.hold.clear()
    app = create_app(
        settings,
        gate=ready_gate()[0],
        exposure=passing_monitor(settings),
        capacity=counted(probe)(settings),
        admin=switch,
    )
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": ONLINE,
        "raw_path": ONLINE.encode(),
        "query_string": b"",
        "headers": [(b"host", b"x"), (b"x-request-id", b"as29-cancel")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": b"", "more_body": False}]
    sent: list[dict] = []

    async def receive():
        if frames:
            return frames.pop()
        await anyio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def main():
        await switch.set_offline("hand-over", None)
        task = asyncio.ensure_future(app(scope, receive, send))
        assert await anyio.to_thread.run_sync(probe.started.wait, WAIT_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    capsys.readouterr()
    try:
        asyncio.run(main())
    finally:
        probe.hold.set()
    assert sent == []
    assert switch.state.offline is False
    assert state.load(directory, test_mode=True).offline is False
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as29-cancel"]
    if log_fails:
        assert (tried, lines) == (["as29-cancel"], [])
        return
    assert [
        (d["method"], d["outcome"], d["status"], d["level"], d["bytes_in"], d["bytes_out"])
        for d in lines
    ] == [("POST", "cancelled", None, "INFO", 0, 0)]


class FsyncPause(state.RealFs):
    """The real file system, paused at `fsync` until `release` is set."""

    def __init__(self) -> None:
        self.paused = threading.Event()
        self.release = threading.Event()

    def fsync(self, fd):  # type: ignore[no-untyped-def]
        self.paused.set()
        assert self.release.wait(WAIT_S)
        super().fsync(fd)


@pytest.mark.td("AS33")
@pytest.mark.parametrize("yields", [False, True], ids=["no-yield", "send-yields-first"])
def test_a_cancel_scope_during_an_onlines_write_lands_at_its_probe(tmp_path, capsys, yields):
    """TD-slice-4c §2.6: a cancel scope cancelled while `online`'s fsync is paused is held
    by the shield until the commit, then lands while `fresh()` awaits the probe, before any
    `send`. Whatever `send` would do, nothing is sent, the line is `cancelled` with
    `status: null`, and the node is online."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    fs = FsyncPause()
    fs.release.set()  # the `offline` below writes unpaused
    switch = AdminSwitch(directory, test_mode=True, fs=fs)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    probe = Probe()
    probe.hold.clear()
    app = create_app(
        settings,
        gate=ready_gate()[0],
        exposure=passing_monitor(settings),
        capacity=counted(probe)(settings),
        admin=switch,
    )
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": ONLINE,
        "raw_path": ONLINE.encode(),
        "query_string": b"",
        "headers": [(b"host", b"x"), (b"x-request-id", b"as33-online-scope")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": b"", "more_body": False}]
    sent: list[str] = []

    async def receive():
        if frames:
            return frames.pop()
        await anyio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        if yields:
            await anyio.sleep(0)
        sent.append(message["type"])

    async def main():
        await switch.set_offline("hand-over", None)
        fs.paused.clear()
        fs.release.clear()
        async with anyio.create_task_group() as tg:
            tg.start_soon(app, scope, receive, send)
            assert await anyio.to_thread.run_sync(fs.paused.wait, WAIT_S)
            tg.cancel_scope.cancel()
            fs.release.set()

    capsys.readouterr()
    try:
        anyio.run(main)
        assert probe.started.wait(WAIT_S)  # it landed in `fresh()`, not before it
    finally:
        probe.hold.set()
    assert sent == []
    assert switch.offline is False
    assert state.load(directory, test_mode=True).offline is False
    lines = [
        d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-online-scope"
    ]
    assert [(d["method"], d["outcome"], d["status"], d["level"]) for d in lines] == [
        ("POST", "cancelled", None, "INFO")
    ]


class RaisingSampler:
    """A sampler whose `fresh()` raises, as a bug in the probe path would."""

    async def fresh(self) -> dict[str, object]:
        raise RuntimeError("boom")


@pytest.mark.td("AS29")
def test_online_still_answers_200_when_its_probe_path_raises(
    fake_ollama, sidecar, contract_schemas
):
    """The change has committed before the probe, so an exception from it gives
    `gpu: null` with `capacity probe failed: <type>`, never a lost answer."""
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], capacity=lambda s: RaisingSampler())
    assert post(car, OFFLINE).status_code == 200
    resp = post(car, ONLINE)
    assert resp.status_code == 200
    doc = resp.json()
    contract_schemas["OnlineResult"].validate(doc)
    assert (doc["offline"], doc["gpu"], doc["gpu_error"]) == (
        False,
        None,
        "capacity probe failed: RuntimeError",
    )


@pytest.mark.td("AS29")
def test_the_contract_pairs_gpu_error_with_a_null_gpu(contract_schemas):
    """`gpu_error` comes with `gpu: null` and never with a `gpu`."""
    import jsonschema

    base = {
        "offline": False,
        "reason": None,
        "since": None,
        "changed_by": None,
        "epoch": "0" * 32,
        "revision": 0,
        "light": "green",
        "light_reason": None,
        "cleared_at": None,
    }
    gpu = {"devices": [], "measured_at": "2026-12-15T06:00:00.000Z"}
    schema = contract_schemas["OnlineResult"]
    schema.validate({**base, "gpu": gpu})
    schema.validate({**base, "gpu": None, "gpu_error": NO_PROBE})
    for bad in ({**base, "gpu": gpu, "gpu_error": "x"}, {**base, "gpu": None}):
        with pytest.raises(jsonschema.ValidationError):
            schema.validate(bad)


@pytest.mark.td("AS29")
def test_online_still_answers_200_when_its_warning_cannot_be_written(
    tmp_path, monkeypatch, contract_schemas
):
    """The change has committed before the warning, so a `gpu_other_use` line that fails to
    write (a closed stdout) still leaves a 200 with the report and the node online on disk,
    and each device over the share still gets its own attempt."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    switch = AdminSwitch(directory, test_mode=True)
    switch.start()
    settings = make_settings("http://127.0.0.1:9", other_use_warn_share=0.0)
    app = create_app(
        settings,
        gate=ready_gate()[0],
        exposure=passing_monitor(settings),
        capacity=counted(Probe())(settings),
        admin=switch,
    )
    real_event = RequestLog.event
    tried: list[int] = []

    def event(self, name, *, level, **fields):  # type: ignore[no-untyped-def]
        if name == "gpu_other_use":
            tried.append(fields["index"])
            raise BrokenPipeError("stdout closed")
        real_event(self, name, level=level, **fields)

    monkeypatch.setattr(RequestLog, "event", event)
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": ONLINE,
        "raw_path": ONLINE.encode(),
        "query_string": b"",
        "headers": [(b"host", b"x"), (b"x-request-id", b"as29-warn-fails")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": b"", "more_body": False}]
    sent: list[dict] = []

    async def receive():
        if frames:
            return frames.pop()
        await anyio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def main():
        await switch.set_offline("hand-over", None)
        await app(scope, receive, send)

    anyio.run(main)
    assert tried == [0, 1]  # both are above a share of 0; each line raised in turn
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200
    doc = json.loads(b"".join(m.get("body", b"") for m in sent[1:]))
    contract_schemas["OnlineResult"].validate(doc)
    assert doc["offline"] is False
    assert [d["index"] for d in doc["gpu"]["devices"]] == [0, 1, 2]
    assert switch.offline is False
    assert state.load(directory, test_mode=True).offline is False
