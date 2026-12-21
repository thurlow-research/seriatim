"""The exposure monitor wired into the sidecar (TD-slice-4a §2.3, §2.4, §3, §4): X5, X6, X9.

- X5: the first check runs before the listener opens; the refusals of gated requests, ahead
  of `NODE_STARTING`; ungated routes, health and status still served; health's reasons.
- X6: recovery with no restart, and the schedule from each check's start, through the
  lifespan, with an injected clock and sleep.
- X9: the test-mode fixture, read at each check by the monitor the app builds itself
  (`test_process.py` runs it again in a sidecar process; `test_config.py` refuses it
  outside test mode).

A test's monitor is a real `ExposureMonitor` over `run_check` (`harness.monitor_for`), with a
listing and probe of the test's own, so only the addresses and outcomes are fake.
"""

from __future__ import annotations

import concurrent.futures
import json
import socket
import threading
import time
from collections.abc import Awaitable, Callable
from ipaddress import IPv4Address
from typing import Any

import anyio
import httpx
import pytest
from harness import (
    LOOPBACK,
    PASSING_ADDRESSES,
    WAIT_S,
    FakeClock,
    Hold,
    ThreadServer,
    all_free,
    collect_status_bodies,
    fixture_file,
    log_lines,
    make_settings,
    monitor_for,
    online_switch,
    raw_connect,
    read_response,
    ready_gate,
    refused_post,
    reserve_socket,
    status,
    wait_for,
)

from seriatim_node import exposure
from seriatim_node.app import ErrorCode, RequestLog, create_app
from seriatim_node.auth import new_key
from seriatim_node.config import Settings
from seriatim_node.exposure import (
    EXPOSED_MESSAGE,
    UNVERIFIED_MESSAGE,
    Address,
    CheckResult,
    Exposure,
    ExposureMonitor,
    Outcome,
    check_bound_s,
)
from seriatim_node.gate import Gate

VERSION_OK = status(200, b'{"version":"0.40.19"}', [(b"content-type", b"application/json")])
CHAT_OK = status(200, b'{"done":true}', [(b"content-type", b"application/json")])
CHAT = b'{"model":"m","messages":[]}'
INFER, ADMIN = new_key(), new_key()
KEYS = [("client-a", "infer", INFER), ("ops", "admin", ADMIN)]


@pytest.fixture(autouse=True)
def _status_bodies(monkeypatch, contract_bodies):
    collect_status_bodies(monkeypatch, contract_bodies)


def bearer(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


class Switch:
    """A probe whose outcome the test sets: every address gets it."""

    def __init__(self, outcome: Outcome) -> None:
        self.outcome = outcome

    def __call__(self, address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        return self.outcome, ""


class Ticks:
    """The monitor's sleep: each call returns only once the test allows one more check."""

    def __init__(self) -> None:
        self.allowed = 0
        self.slept: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.slept.append(seconds)
        n = len(self.slept)
        while self.allowed < n:
            await anyio.sleep(0.002)

    def next_check(self) -> None:
        self.allowed += 1


def listing() -> list[Address]:
    return list(PASSING_ADDRESSES)


def switched(
    switch: Switch, *, clock: Callable[[], float] = time.monotonic, sleep: Any = None
) -> Callable[[Settings], ExposureMonitor]:
    """`start_sidecar`'s `exposure`: a monitor over `switch`, with this clock and sleep."""

    def build(settings: Settings) -> ExposureMonitor:
        kw = {} if sleep is None else {"sleep": sleep}
        return monitor_for(settings, listing, switch, clock=clock, **kw)

    return build


def chat(car, **kw: Any) -> httpx.Response:
    return httpx.post(car.url + "/api/chat", content=CHAT, timeout=WAIT_S, **kw)


def health(car) -> httpx.Response:
    return httpx.get(car.url + "/seriatim/health", timeout=WAIT_S)


def status_doc(car, **kw: Any) -> dict:
    resp = httpx.get(car.url + "/seriatim/status", timeout=WAIT_S, **kw)
    assert resp.status_code == 200, resp.text
    return resp.json()


def exposure_lines(text: str) -> list[dict]:
    docs = [json.loads(x) for x in text.splitlines() if x.startswith('{"ts"')]
    return [d for d in docs if d["event"] == "exposure"]


async def drive_lifespan(app: Any, during: Callable[[list[dict]], Awaitable[None]]) -> list[dict]:
    """Run the app's lifespan by hand: startup, then `during(sent)` (it sees each message the
    app has sent so far), then shutdown. Returns every message the app sent."""
    to_app, from_test = anyio.create_memory_object_stream[dict](4)
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    async with to_app, from_test, anyio.create_task_group() as tg:
        scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}
        tg.start_soon(app, scope, from_test.receive, send)
        await to_app.send({"type": "lifespan.startup"})
        await during(sent)
        await to_app.send({"type": "lifespan.shutdown"})
        with anyio.fail_after(WAIT_S):
            while sent[-1]["type"] != "lifespan.shutdown.complete":
                await anyio.sleep(0.002)
    return sent


async def until(predicate: Callable[[], object]) -> None:
    with anyio.fail_after(WAIT_S):
        while not predicate():
            await anyio.sleep(0.002)


# --- X5: the first check gates the listener ----------------------------------------------------


@pytest.mark.td("X5")
def test_the_lifespan_waits_for_the_first_check():
    settings = make_settings("http://127.0.0.1:11435")
    entered, release = threading.Event(), threading.Event()

    def held(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        entered.set()
        release.wait(WAIT_S)
        return Outcome.REFUSED, ""

    monitor = monitor_for(settings, listing, held)
    app = create_app(settings, gate=ready_gate()[0], exposure=monitor, admin=online_switch())

    async def during(sent: list[dict]) -> None:
        await until(entered.is_set)
        await anyio.sleep(0.2)
        assert sent == [] and monitor.result is None  # startup has not completed
        release.set()
        await until(lambda: sent)
        assert sent == [{"type": "lifespan.startup.complete"}]
        assert monitor.current() is Exposure.LOCAL_ONLY

    sent = anyio.run(drive_lifespan, app, during)
    assert [m["type"] for m in sent] == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


@pytest.mark.td("X5")
def test_no_listener_accepts_until_the_first_check_ends(fake_ollama):
    """uvicorn opens its listener only after the lifespan's startup: while the first check is
    held, nothing accepts on the port (refused on Linux and Windows, unanswered on macOS)."""
    fake_ollama.script("POST", "/api/chat", CHAT_OK)
    settings = make_settings(fake_ollama.url)
    entered, release = threading.Event(), threading.Event()

    def held(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        entered.set()
        release.wait(WAIT_S)
        return Outcome.CONNECTED, ""

    app = create_app(
        settings,
        gate=ready_gate()[0],
        exposure=monitor_for(settings, listing, held),
        admin=online_switch(),
    )
    server = ThreadServer(app, reserve_socket(), lifespan="on")
    server.thread.start()  # not `start()`, which waits for `started`
    try:
        assert entered.wait(WAIT_S)
        # Time for uvicorn to open its listener, had the startup not waited for the check: the
        # probe below must not merely win a race against a listener that is about to open.
        time.sleep(0.2)
        assert not server.server.started
        try:
            conn = socket.create_connection((LOOPBACK, server.port), timeout=0.5)
        except OSError:
            accepted = False
        else:
            conn.close()
            accepted = True
        assert not accepted
        assert not server.server.started
        release.set()
        wait_for(lambda: server.server.started)
        resp = refused_post(f"http://{LOOPBACK}:{server.port}/api/chat")
        assert (resp.status_code, resp.json()["error_code"]) == (503, "OLLAMA_EXPOSED")
        assert fake_ollama.requests == []
    finally:
        release.set()
        server.stop()


# --- X5: the refusals ---------------------------------------------------------------------------


@pytest.mark.td("X5")
def test_an_exposed_node_refuses_a_gated_request_before_its_body(fake_ollama, sidecar, capsys):
    fake_ollama.script("POST", "/api/chat", CHAT_OK)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, exposure=switched(Switch(Outcome.CONNECTED)))
    capsys.readouterr()
    with raw_connect(car.port) as sock:
        # a declared 10 MiB body, none of it sent: the refusal can't have read it
        sock.sendall(
            b"POST /api/chat HTTP/1.1\r\nHost: x\r\nX-Request-Id: x5-exposed\r\n"
            b"Content-Length: 10485760\r\n\r\n"
        )
        resp = read_response(sock)
    assert resp.status == 503
    doc = json.loads(resp.body)
    assert doc == {
        "error": EXPOSED_MESSAGE,
        "error_code": "OLLAMA_EXPOSED",
        "retryable": False,
        "replay_safe": True,
        "source": "sidecar",
        "node": "node-a",
    }
    assert resp.header("retry-after") == []
    assert resp.header("x-seriatim-gate") == ["refused"]
    assert resp.header("connection") == ["close"]
    assert resp.header("x-request-id") == ["x5-exposed"]
    assert fake_ollama.requests == []
    assert [s.state.value for s in gate.slots()] == ["free"]
    car.server.stop()  # every line has been written
    (line,) = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "x5-exposed"]
    del line["ts"]
    wait_ms = line.pop("wait_ms")
    # From the request's arrival to the refusal: no longer than the test's own wait.
    assert isinstance(wait_ms, float) and 0 <= wait_ms <= WAIT_S * 1000
    assert line == {
        "level": "INFO",
        "event": "request",
        "request_id": "x5-exposed",
        "method": "POST",
        "path": "/api/chat",
        "kind": "gated",
        "scope": "infer",
        "known": True,
        "client": None,
        "model": None,
        "outcome": "exposure",
        "status": 503,
        "slot_end": "none",
        "hold_ms": None,
        "bytes_in": 0,
        "bytes_out": len(resp.body),
        "node": "node-a",
    }


@pytest.mark.td("X5")
def test_an_unverified_node_refuses_with_retry_after(fake_ollama, sidecar):
    clock = FakeClock()
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        exposure=switched(Switch(Outcome.TIMEOUT), clock=clock),
    )
    clock.advance(12.4)  # the next check is due 30 s after this one started
    resp = refused_post(car.url + "/api/chat")
    assert resp.status_code == 503
    doc = resp.json()
    assert doc == {
        "error": UNVERIFIED_MESSAGE,
        "error_code": "EXPOSURE_UNVERIFIED",
        "retryable": True,
        "replay_safe": True,
        "retry_after": 18,
        "source": "sidecar",
        "node": "node-a",
    }
    assert resp.headers.get_list("retry-after") == ["18"]
    assert resp.headers["x-seriatim-gate"] == "refused"
    assert fake_ollama.requests == []


@pytest.mark.td("X5")
def test_exposed_comes_before_node_starting(fake_ollama, sidecar):
    clock = FakeClock()
    starting = Gate(1, 15, 10, 1800, clock=clock)  # in its startup quarantine
    car = sidecar(fake_ollama.url, gate=starting, exposure=switched(Switch(Outcome.CONNECTED)))
    assert starting.starting()
    resp = refused_post(car.url + "/api/chat")
    assert (resp.status_code, resp.json()["error_code"]) == (503, "OLLAMA_EXPOSED")
    assert "retry-after" not in resp.headers
    clock.advance(10)  # the quarantine is over; still exposed
    resp = refused_post(car.url + "/api/chat")
    assert resp.json()["error_code"] == "OLLAMA_EXPOSED"
    assert [s.state.value for s in starting.slots()] == ["free"]


@pytest.mark.td("X5")
def test_an_exposed_node_still_serves_ungated_routes_health_and_status(fake_ollama, sidecar):
    fake_ollama.script("GET", "/api/tags", status(200, b'{"models":[]}'))
    fake_ollama.script("POST", "/api/pull", status(200, b'{"status":"success"}'))
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    fake_ollama.script("GET", "/api/ps", status(200, b'{"models":[]}'))
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        exposure=switched(Switch(Outcome.CONNECTED)),
        keys=KEYS,
    )
    tags = httpx.get(car.url + "/api/tags", headers=bearer(INFER), timeout=WAIT_S)
    assert (tags.status_code, tags.headers["x-seriatim-gate"]) == (200, "ungated")
    pull = httpx.post(
        car.url + "/api/pull", content=b'{"model":"m"}', headers=bearer(ADMIN), timeout=WAIT_S
    )
    assert (pull.status_code, pull.headers["x-seriatim-gate"]) == (200, "ungated")
    resp = health(car)
    assert (resp.status_code, resp.json()) == (
        503,
        {"status": "degraded", "reasons": ["ollama_exposed"]},
    )
    doc = status_doc(car, headers=bearer(INFER))
    assert doc["ollama"] == {"reachable": True, "version": "0.40.19", "exposure": "exposed"}
    # Auth still comes first: a gated request with no key learns nothing (T11).
    resp = refused_post(car.url + "/api/chat")
    assert (resp.status_code, resp.json()["error_code"]) == (401, "AUTH_MISSING")
    resp = refused_post(car.url + "/api/chat", headers=bearer(INFER))
    assert resp.json()["error_code"] == "OLLAMA_EXPOSED"


@pytest.mark.td("X5")
def test_health_gives_the_exposure_reason_last(fake_ollama, sidecar):
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    switch = Switch(Outcome.TIMEOUT)
    ticks = Ticks()
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], exposure=switched(switch, sleep=ticks))
    resp = health(car)
    assert resp.json() == {"status": "degraded", "reasons": ["exposure_unverified"]}
    switch.outcome = Outcome.CONNECTED
    ticks.next_check()
    wait_for(lambda: car.app.exposure.current() is Exposure.EXPOSED)
    assert health(car).json() == {"status": "degraded", "reasons": ["ollama_exposed"]}


@pytest.mark.td("X5")
def test_health_with_ollama_down_starting_and_exposed(sidecar):
    down = reserve_socket()  # bound, never listening
    try:
        starting = Gate(1, 15, 10, 1800, clock=FakeClock())
        car = sidecar(
            f"http://127.0.0.1:{down.getsockname()[1]}",
            gate=starting,
            exposure=switched(Switch(Outcome.CONNECTED)),
            health_probe_timeout_s=0.5,
        )
        resp = health(car)
        assert resp.status_code == 503
        assert resp.json() == {
            "status": "degraded",
            "reasons": ["ollama_unreachable", "starting", "ollama_exposed"],
        }
        assert "192.0.2" not in resp.text  # never an address (T12)
    finally:
        down.close()


# --- X6: recovery and the schedule ---------------------------------------------------------------


@pytest.mark.td("X6")
def test_a_node_recovers_at_the_next_passing_check_without_a_restart(fake_ollama, sidecar):
    fake_ollama.script("POST", "/api/chat", CHAT_OK)
    switch, ticks, clock = Switch(Outcome.CONNECTED), Ticks(), FakeClock()
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, exposure=switched(switch, clock=clock, sleep=ticks))
    monitor = car.app.exposure
    assert refused_post(car.url + "/api/chat").json()["error_code"] == "OLLAMA_EXPOSED"
    wait_for(lambda: ticks.slept)
    assert ticks.slept == [30.0]  # not a pass: the next check 30 s after this one started
    switch.outcome = Outcome.TIMEOUT
    clock.advance(30)
    ticks.next_check()
    wait_for(lambda: len(ticks.slept) == 2)  # the check has ended, and the next is scheduled
    assert monitor.current() is Exposure.UNVERIFIED
    clock.advance(7.5)  # the Retry-After follows the time to the next check
    resp = refused_post(car.url + "/api/chat")
    assert (resp.json()["retry_after"], resp.headers["retry-after"]) == (23, "23")
    switch.outcome = Outcome.REFUSED
    clock.advance(22.5)
    ticks.next_check()
    wait_for(lambda: len(ticks.slept) == 3)
    assert monitor.current() is Exposure.LOCAL_ONLY
    resp = chat(car)
    assert (resp.status_code, resp.headers["x-seriatim-gate"]) == (200, "acquired")
    assert [r.raw_path for r in fake_ollama.requests] == [b"/api/chat"]
    # each sleep runs from its check's start: 30 s after a non-pass, 300 s after the pass
    assert ticks.slept == [30.0, 30.0, 300.0]


def scripted_check(
    clock: FakeClock, script: list[tuple[Exposure, float]], spans: list[tuple[float, float]]
) -> Callable[[], Awaitable[CheckResult]]:
    """A check that gives each scripted state, taking `took` seconds of the injected clock,
    and records its start and end."""
    steps = iter(script)

    async def check() -> CheckResult:
        state, took = next(steps)
        start = clock()
        clock.advance(took)
        spans.append((start, clock()))
        reason = {"local_only": "refused", "exposed": "connected"}.get(state, "probe_timeout")
        exposed = PASSING_ADDRESSES[:1] if state is Exposure.EXPOSED else ()
        return CheckResult(state, reason, 2, exposed, (), start, clock())

    return check


def run_schedule(
    script: list[tuple[Exposure, float]], capsys
) -> tuple[list[float], list[tuple[float, float]], list[dict]]:
    """The app's lifespan with a monitor over `script`: the first check, then the loop, until
    every scripted check has run. Returns the sleeps, the checks' spans and the lines."""
    settings = make_settings("http://127.0.0.1:11435")
    clock = FakeClock()
    spans: list[tuple[float, float]] = []
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)
        if len(spans) == len(script):
            await anyio.sleep_forever()  # until shutdown cancels the loop

    monitor = ExposureMonitor(
        scripted_check(clock, script, spans),
        RequestLog(settings.log_level, settings.id),
        port=11435,
        probe_timeout_s=settings.exposure_probe_timeout_s,
        clock=clock,
        sleep=sleep,
    )
    app = create_app(settings, gate=ready_gate()[0], exposure=monitor, admin=online_switch())
    capsys.readouterr()

    async def during(sent: list[dict]) -> None:
        await until(lambda: len(spans) == len(script) and len(sleeps) == len(script))

    anyio.run(drive_lifespan, app, during)
    return sleeps, spans, exposure_lines(capsys.readouterr().out)


@pytest.mark.td("X6")
def test_the_schedule_runs_from_each_checks_start(capsys):
    L, U, E = Exposure.LOCAL_ONLY, Exposure.UNVERIFIED, Exposure.EXPOSED
    script = [(L, 10.0), (U, 10.0), (E, 10.0), (U, 45.0), (L, 10.0), (L, 10.0)]
    sleeps, spans, lines = run_schedule(script, capsys)
    # a pass: 300 s from its start (sleep 290); not a pass: 30 s (sleep 20); a check that
    # outlasts retry_s: at once (sleep 0)
    assert sleeps == [290.0, 20.0, 20.0, 0.0, 290.0, 290.0]
    starts = [start for start, _ in spans]
    assert [b - a for a, b in zip(starts, starts[1:], strict=False)] == [
        300.0,
        30.0,
        30.0,
        45.0,
        300.0,
    ]
    assert all(start >= end for (_, end), (start, _) in zip(spans, spans[1:], strict=False))
    assert [(d["level"], d["state"]) for d in lines] == [
        ("INFO", "local_only"),
        ("WARNING", "unverified"),
        ("ERROR", "exposed"),
        ("WARNING", "unverified"),
        ("INFO", "local_only"),  # a change back to a pass; the unchanged pass after it: nothing
    ]
    assert lines[2]["exposed"] == ["192.0.2.10"]


@pytest.mark.td("X6")
def test_an_hour_of_passes_is_never_trusted_past_the_bound(capsys):
    script = [(Exposure.LOCAL_ONLY, 7.0)] * 13
    sleeps, spans, lines = run_schedule(script, capsys)
    starts = [start for start, _ in spans]
    assert [b - a for a, b in zip(starts, starts[1:], strict=False)] == [300.0] * 12
    assert starts[-1] - starts[0] == 3600.0
    # each pass is replaced before it goes stale: the next starts 300 s after it started and
    # ends 7 s later, within interval_s + check_bound_s (316 s at the defaults)
    stale_after = 300 + check_bound_s(5.0)
    pairs = zip(spans, spans[1:], strict=False)
    assert all(end - start < stale_after for (start, _), (_, end) in pairs)
    assert [(d["level"], d["state"]) for d in lines] == [("INFO", "local_only")]


# --- X9: the fixture, through the monitor the app builds ------------------------------------------


@pytest.mark.td("X9")
def test_the_app_reads_the_fixture_at_each_check(fake_ollama, tmp_path):
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    fake_ollama.script("POST", "/api/chat", CHAT_OK)
    path = fixture_file(tmp_path / "exposure.json", "connected")
    settings = make_settings(fake_ollama.url, exposure_fixture=path)
    app = create_app(
        settings, gate=ready_gate()[0], admin=online_switch()
    )  # no monitor given: the app builds it
    server = ThreadServer(app, reserve_socket(), lifespan="on").start()
    url = f"http://{LOOPBACK}:{server.port}"
    try:
        monitor = app.exposure
        assert (monitor.result.state, monitor.result.probed) == (Exposure.EXPOSED, 2)
        assert refused_post(url + "/api/chat").json()["error_code"] == "OLLAMA_EXPOSED"
        resp = httpx.get(url + "/seriatim/health", timeout=WAIT_S)
        assert resp.json() == {"status": "degraded", "reasons": ["ollama_exposed"]}
        # Rewritten between two checks: the next check reads it again. Each check runs on the
        # server's loop, beside `run()`, as the monitor's one-loop contract requires.
        fixture_file(path, "refused")
        server.call(monitor.first_check)
        assert monitor.current() is Exposure.LOCAL_ONLY
        assert httpx.post(url + "/api/chat", content=CHAT, timeout=WAIT_S).status_code == 200
        assert httpx.get(url + "/seriatim/health", timeout=WAIT_S).status_code == 200
        path.write_text("{", encoding="utf-8")  # malformed: a listing failure, fail closed
        server.call(monitor.first_check)
        assert (monitor.result.state, monitor.result.reason) == (
            Exposure.UNVERIFIED,
            "listing_failed",
        )
        resp = refused_post(url + "/api/chat")
        assert resp.json()["error_code"] == "EXPOSURE_UNVERIFIED"
    finally:
        server.stop()


@pytest.mark.td("X9")
def test_without_a_fixture_the_app_checks_the_nodes_own_addresses(monkeypatch):
    """The monitor the app builds itself: the system's listing and the TCP probe, at Ollama's
    port and the configured probe timeout, with REQ-19's schedule."""
    calls: list[tuple[Address, int, float]] = []
    listed = [Address(IPv4Address("198.51.100.7"))]

    def fake_probe(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        calls.append((address, port, timeout_s))
        return Outcome.REFUSED, ""

    monkeypatch.setattr(exposure, "system_addresses", lambda: listed)
    monkeypatch.setattr(exposure, "probe", fake_probe)
    settings = make_settings("http://127.0.0.1:11437", exposure_probe_timeout_s=2.5)
    app = create_app(settings, gate=ready_gate()[0], admin=online_switch())
    assert app.exposure is None

    async def during(sent: list[dict]) -> None:
        await until(lambda: sent)
        assert sent == [{"type": "lifespan.startup.complete"}]

    anyio.run(drive_lifespan, app, during)
    monitor = app.exposure
    assert calls == [(listed[0], 11437, 2.5)]
    assert (monitor.result.state, monitor.result.probed) == (Exposure.LOCAL_ONLY, 1)
    assert monitor.stale_after_s == 300 + check_bound_s(2.5)
    assert (monitor._interval_s, monitor._retry_s, monitor._port) == (300, 30, 11437)
    assert monitor._sleep is anyio.sleep and monitor._clock is time.monotonic
    assert app.proxy.exposure is monitor


@pytest.mark.td("X9")
def test_an_injected_monitor_is_the_one_the_proxy_and_health_use(fake_ollama, sidecar):
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0])
    assert car.app.proxy.exposure is car.app.exposure
    assert car.app.exposure.current() is Exposure.LOCAL_ONLY
    assert health(car).json() == {"status": "ok"}


@pytest.mark.td("X5")
def test_an_unverified_node_keeps_its_slot_free_for_a_held_upstream(fake_ollama, sidecar):
    """A refusal never takes a slot: with a request already admitted and held, the node going
    unverified refuses the next with EXPOSURE_UNVERIFIED, not GPU_BUSY."""
    hold = Hold()
    fake_ollama.script("POST", "/api/chat", hold)
    switch, ticks = Switch(Outcome.REFUSED), Ticks()
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, exposure=switched(switch, sleep=ticks))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    held = pool.submit(chat, car)
    hold.wait_entered()
    switch.outcome = Outcome.ERROR
    ticks.next_check()
    wait_for(lambda: car.app.exposure.current() is Exposure.UNVERIFIED)
    resp = refused_post(car.url + "/api/chat")
    assert resp.json()["error_code"] == ErrorCode.EXPOSURE_UNVERIFIED.value
    hold.release()
    assert held.result(WAIT_S).status_code == 200  # admitted work runs to completion
    pool.shutdown()
    wait_for(lambda: all_free(gate))  # freed after the body is sent: the client may see it first
