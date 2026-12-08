"""`GET /seriatim/status` over real sockets (TD-slice-4a §2.3, ST5; REQ-17, REQ-5, REQ-22).

Auth and the route's rows (TD-slice-2 §4), the 200's headers and its document, the reads
through status's own client (a stalled Ollama, a full ungated pool, health beside a stalled
`/api/ps`), the quarantine and exposure, and the route's one line. Every status document a
test here makes is validated against the contract's `NodeStatus` at teardown
(`collect_status_bodies`).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import socket
import time
from typing import Any

import httpx
import pytest
from harness import (
    LOOPBACK,
    PASSING_ADDRESSES,
    PROCESS_S,
    TIMING_BOUND_S,
    WAIT_S,
    FakeClock,
    Hold,
    collect_status_bodies,
    drip_body,
    exchange_body,
    log_lines,
    monitor_for,
    raw_connect,
    read_response,
    ready_gate,
    replay,
    stall_headers,
    status,
    timer_slack,
    unanswered,
    wait_for,
)

from seriatim_node import status as status_module
from seriatim_node.app import _Dispatcher
from seriatim_node.auth import new_key
from seriatim_node.exposure import Outcome
from seriatim_node.gate import Gate

VERSION_OK = status(200, b'{"version":"0.40.19"}', [(b"content-type", b"application/json")])
CAPTURED = json.loads(exchange_body("ps"))["models"]
INFER, ADMIN = new_key(), new_key()
KEYS = [("client-a", "infer", INFER), ("ops", "admin", ADMIN)]
# The holder's start on the wall clock: x.1236 s, so a time rounded to the millisecond shows
# .124 where one truncated would show .123 (TD-slice-4a §2.2, "Rounding").
HELD_WALL = 1.7e9 + 0.1236
HELD_AT = "2023-11-14T22:13:20.124Z"


@pytest.fixture(autouse=True)
def _status_bodies(monkeypatch, contract_bodies):
    collect_status_bodies(monkeypatch, contract_bodies)


def bearer(key: str) -> tuple[str, str]:
    return ("authorization", f"Bearer {key}")


def get_status(
    car,
    *headers: tuple[str, str],
    method: str = "GET",
    path: str = "/seriatim/status",
    client: httpx.Client | None = None,
):
    """One request. A timed request passes a `client` made before its clock starts: httpx
    builds a client's TLS context, parsing the whole CA bundle, when the client is made, and
    that is the test's work, not the sidecar's (#181)."""
    if client is None:
        return httpx.request(method, car.url + path, headers=list(headers), timeout=WAIT_S)
    return client.request(method, car.url + path, headers=list(headers))


def ollama_ok(fake) -> None:
    fake.script("GET", "/api/version", VERSION_OK)
    fake.script("GET", "/api/ps", replay("ps"))


def held_gate() -> tuple[Gate, FakeClock]:
    """A ready gate with its one slot held for 12.34 s by a chat whose model is known."""
    clock = FakeClock()
    gate = Gate(1, 15, 10, 1800, clock=clock, wall=lambda: HELD_WALL)
    clock.advance(10)
    lease = gate.try_acquire("/api/chat", "rid-held")
    lease.set_model("qwen2.5:0.5b")
    clock.advance(12.34)
    return gate, clock


def in_background(fn, *args: Any, **kwargs: Any) -> concurrent.futures.Future:
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn, *args, **kwargs)
    pool.shutdown(wait=False)
    return future


HELD_FULL = {
    "state": "held",
    "path": "/api/chat",
    "model": "qwen2.5:0.5b",
    "request_id": "rid-held",
    "started_at": HELD_AT,
    "elapsed_s": 12.3,
    "drain_remaining_s": None,
}
HELD_REDACTED = HELD_FULL | {"path": None, "model": None, "request_id": None}


# --- ST5: auth, the headers and the document ---------------------------------------------------


@pytest.mark.td("ST5")
def test_status_needs_a_key_and_redacts_for_infer(fake_ollama, sidecar):
    ollama_ok(fake_ollama)
    gate, _ = held_gate()
    car = sidecar(fake_ollama.url, gate=gate, keys=KEYS)
    cases = [
        ((), 401, "AUTH_MISSING"),
        ((bearer(new_key()),), 401, "AUTH_INVALID"),
        ((bearer(INFER), bearer(ADMIN)), 400, "AUTH_AMBIGUOUS"),
    ]
    for headers, code, error_code in cases:
        resp = get_status(car, *headers)
        assert (resp.status_code, resp.json()["error_code"]) == (code, error_code), headers
    infer = get_status(car, bearer(INFER), ("x-request-id", "st5-infer"))
    admin = get_status(car, bearer(ADMIN))
    for resp in (infer, admin):
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json"
        assert resp.headers.get_list("x-seriatim-gate") == ["ungated"]
        assert resp.headers.get_list("x-seriatim-node") == ["node-a"]
        assert len(resp.headers.get_list("x-request-id")) == 1
    assert infer.headers["x-request-id"] == "st5-infer"
    full, redacted = admin.json(), infer.json()
    assert full["slots"] == [HELD_FULL]
    assert redacted["slots"] == [HELD_REDACTED]
    assert redacted.keys() == full.keys()
    for doc in (full, redacted):
        assert doc["node"] == "node-a" and doc["starting"] is False
        assert doc["loaded_models"] == CAPTURED
        assert "loaded_models_error" not in doc
        assert doc["ollama"] == {"reachable": True, "version": "0.40.19", "exposure": "local_only"}
        assert doc["capacity"]["source"] == "unavailable"
    reads = sorted(r.raw_path for r in fake_ollama.requests)
    assert reads == sorted([b"/api/ps", b"/api/version"] * 2)  # read on each request (Q13)


@pytest.mark.td("ST5")
def test_the_status_routes_other_rows(fake_ollama, sidecar):
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], keys=KEYS)
    resp = get_status(car, bearer(INFER), method="POST")
    assert (resp.status_code, resp.json()["error_code"]) == (403, "FORBIDDEN_SCOPE")
    resp = get_status(car, bearer(ADMIN), method="POST")
    assert (resp.status_code, resp.json()["error_code"]) == (405, "METHOD_NOT_ALLOWED")
    assert resp.headers["allow"] == "GET"
    resp = get_status(car, bearer(ADMIN), path="/seriatim/status/")
    assert (resp.status_code, resp.json()["error_code"]) == (404, "NOT_FOUND")
    resp = get_status(car, bearer(INFER), path="/seriatim/status/")
    assert resp.status_code == 403
    assert fake_ollama.requests == []  # never forwarded


@pytest.mark.td("ST5")
def test_unauthenticated_test_mode_sees_status_in_full(fake_ollama, sidecar, contract_bodies):
    ollama_ok(fake_ollama)
    gate, _ = held_gate()
    car = sidecar(fake_ollama.url, gate=gate)
    resp = get_status(car)
    assert resp.status_code == 200
    assert resp.json()["slots"] == [HELD_FULL]
    # The document is collected, so teardown validates it against `NodeStatus`.
    assert contract_bodies.status == [resp.content]


# Valid JSON the route's `JSONResponse` can't serialize: a number that overflows a float reads
# as an infinity, and a lone surrogate escape as a string UTF-8 can't encode.
UNSERIALIZABLE = [b"1e999", b"-1e999", b'"\\ud800"', b'"\\udfff"']


@pytest.mark.td("ST1")
@pytest.mark.parametrize("number", UNSERIALIZABLE)
def test_a_value_the_route_cant_serialize_is_unreadable(number):
    ps = httpx.Response(200, content=b'{"models": [{"size": %s}]}' % number)
    assert status_module.loaded_models(ps, None) == (None, status_module.PS_UNREADABLE)
    version = httpx.Response(200, content=b'{"version": "0.40.19", "x": %s}' % number)
    assert status_module.ollama_version((version, None)) is None


@pytest.mark.td("ST1")
def test_a_lone_surrogate_in_a_key_is_unreadable():
    ps = httpx.Response(200, content=b'{"models": [{"\\ud800": 1}]}')
    assert status_module.loaded_models(ps, None) == (None, status_module.PS_UNREADABLE)


@pytest.mark.td("ST1")
def test_a_surrogate_pair_is_kept():
    pair = b'{"models": [{"name": "\\ud83d\\ude00"}]}'
    assert status_module.loaded_models(httpx.Response(200, content=pair), None) == (
        [{"name": "\U0001f600"}],
        None,
    )


@pytest.mark.td("ST1")
def test_a_large_integer_and_a_finite_float_are_kept():
    big = 10**400  # an int of any size serializes; only a float can overflow
    ps = httpx.Response(200, content=b'{"models": [{"size": %d, "f": 1.5e308}]}' % big)
    assert status_module.loaded_models(ps, None) == ([{"size": big, "f": 1.5e308}], None)


@pytest.mark.td("ST5")
@pytest.mark.parametrize("number", UNSERIALIZABLE)
def test_an_unserializable_ps_value_is_a_200_with_an_error(number, fake_ollama, sidecar):
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    body = b'{"models": [{"name": "m", "size": %s}]}' % number
    fake_ollama.script(
        "GET", "/api/ps", status(200, body, [(b"content-type", b"application/json")])
    )
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], keys=KEYS)
    resp = get_status(car, bearer(ADMIN))
    assert resp.status_code == 200
    doc = resp.json()
    assert doc["loaded_models"] is None
    assert doc["loaded_models_error"] == "unreadable /api/ps response"
    assert doc["ollama"]["reachable"] is True


# --- ST5: status's own client -----------------------------------------------------------------


@pytest.mark.td("ST5")
@pytest.mark.parametrize(
    "behaviour",
    [stall_headers, lambda: drip_body(100, 0.1)],
    ids=["headers", "drip"],  # a drip never trips a per-read timeout: the bound is total
)
def test_a_stalled_ollama_is_in_the_document(behaviour, fake_ollama, sidecar):
    fake_ollama.script("GET", "/api/version", behaviour())
    fake_ollama.script("GET", "/api/ps", behaviour())
    probe_s = 1.0
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], health_probe_timeout_s=probe_s)
    with httpx.Client(timeout=WAIT_S) as client:
        started = time.perf_counter()
        resp = get_status(car, client=client)
        elapsed = time.perf_counter() - started
    assert resp.status_code == 200
    assert probe_s - timer_slack() < elapsed < probe_s + TIMING_BOUND_S
    doc = resp.json()
    assert doc["loaded_models"] is None
    assert doc["loaded_models_error"] == "ollama unreachable"
    assert doc["ollama"] == {"reachable": False, "version": None, "exposure": "local_only"}
    fake_ollama.release.set()


def _timings(fake_ollama, car, client: httpx.Client) -> dict[str, float | str]:
    """#181 diagnosis, in seconds: how long each server thread's event loop takes to run a
    no-op, and a direct `/api/version` from this thread to the fake, past the sidecar."""

    def loop_lag(server) -> float | str:
        if server.loop is None:
            return "no loop"
        started = time.perf_counter()
        try:
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0), server.loop).result(WAIT_S)
        except Exception as exc:  # noqa: BLE001 - a diagnosis, not an assertion
            return type(exc).__name__
        return round(time.perf_counter() - started, 4)

    async def connect() -> float:
        began = time.perf_counter()
        _, writer = await asyncio.open_connection(LOOPBACK, fake_ollama.server.port)
        writer.close()
        return round(time.perf_counter() - began, 4)

    async def get() -> str:
        began = time.perf_counter()
        async with httpx.AsyncClient(timeout=WAIT_S) as fresh:
            code = (await fresh.get(fake_ollama.url + "/api/version")).status_code
        return f"{code} in {round(time.perf_counter() - began, 4)}"

    def in_sidecar(coro_fn) -> object:
        """The same call, made on the sidecar's own event loop, as status's reads are."""
        try:
            return asyncio.run_coroutine_threadsafe(coro_fn(), car.server.loop).result(WAIT_S)
        except Exception as exc:  # noqa: BLE001 - a diagnosis, not an assertion
            return type(exc).__name__

    started = time.perf_counter()
    try:
        code: int | str = client.get(fake_ollama.url + "/api/version").status_code
    except httpx.HTTPError as exc:
        code = type(exc).__name__
    direct = round(time.perf_counter() - started, 4)
    return {
        "fake_loop": loop_lag(fake_ollama.server),
        "sidecar_loop": loop_lag(car.server),
        "fake_version": direct,
        "fake_version_result": code,
        "sidecar_loop_connect": in_sidecar(connect),
        "sidecar_loop_get": in_sidecar(get),
    }


@pytest.mark.td("ST5")
def test_status_reads_beside_a_full_ungated_pool(fake_ollama, sidecar):
    """Every connection of the shared ungated client is held by an `/api/tags` the fake keeps
    open: status still answers at once, through its own client."""
    hold = Hold()
    fake_ollama.script("GET", "/api/tags", hold)
    ollama_ok(fake_ollama)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0])
    # Filling the pool is setup, not the measurement, so it gets the process wait, and its
    # 16 requests are written from this thread on sockets that wait as long: a request whose
    # client gave up first (an httpx client's WAIT_S read timeout, #181) frees its upstream
    # connection, and the pool could then never be full. Only status's answer is timed.
    tags: list[socket.socket] = []
    client = httpx.Client(timeout=WAIT_S)  # made, with its TLS context, before the clock
    try:
        before = _timings(fake_ollama, car, client)  # #181: the same, with nothing held
        for _ in range(16):
            tags.append(raw_connect(car.port, PROCESS_S))
        for sock in tags:
            sock.sendall(b"GET /api/tags HTTP/1.1\r\nhost: sidecar\r\n\r\n")
        wait_for(lambda: hold.entered >= 16, PROCESS_S)  # the pool's 16 (new_ungated_client)
        held = _timings(fake_ollama, car, client)  # #181: which thread is slow with 16 held
        try:
            started = time.perf_counter()
            resp = get_status(car, client=client)
            elapsed = time.perf_counter() - started
            assert resp.status_code == 200
            doc = resp.json()
            # The document says which read was slow if the time is over (#181).
            upstream = {k: doc.get(k) for k in ("ollama", "loaded_models", "loaded_models_error")}
            seen = {"elapsed": elapsed, "before": before, "held": held, **upstream}
            assert elapsed < car.settings.health_probe_timeout_s + TIMING_BOUND_S, json.dumps(seen)
            assert doc["ollama"]["reachable"] is True
            assert doc["loaded_models"] == CAPTURED
            assert hold.entered == 16 and unanswered(tags)
            assert not hold.disconnected_at and not hold.finished  # all 16 still held
        finally:
            hold.release_all()
        assert [read_response(sock).status for sock in tags] == [200] * 16
    finally:
        client.close()
        for sock in tags:
            sock.close()


@pytest.mark.td("ST5")
def test_health_answers_while_statuss_api_ps_is_stalled(fake_ollama, sidecar):
    """Status's stalled `/api/ps` never delays health, which has its own client: a probe
    started while it is stalled answers before status's deadline does."""
    hold = Hold()
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    fake_ollama.script("GET", "/api/ps", hold)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0])
    probe_s = car.settings.health_probe_timeout_s
    assert probe_s > TIMING_BOUND_S  # 2 s, so the ordering below can't be a timer's slip
    # Both clients made, with their TLS contexts, before the clock.
    with httpx.Client(timeout=WAIT_S) as reader, httpx.Client(timeout=WAIT_S) as health:
        started = time.perf_counter()
        pending = in_background(get_status, car, client=reader)
        try:
            hold.wait_entered()
            asked = time.perf_counter()
            resp = health.get(car.url + "/seriatim/health")
            answered = time.perf_counter()
            status_done = pending.done()
            assert resp.status_code == 200 and resp.json() == {"status": "ok"}
            assert answered - asked < TIMING_BOUND_S
            assert not status_done  # health answered first
            doc = pending.result(WAIT_S).json()
        finally:
            hold.release_all()
        ended = time.perf_counter()
    assert ended - started < probe_s + TIMING_BOUND_S
    assert doc["loaded_models"] is None
    assert doc["loaded_models_error"] == "ollama unreachable"
    assert doc["ollama"] == {"reachable": True, "version": "0.40.19", "exposure": "local_only"}


# --- ST5: served whatever the state -------------------------------------------------------------


@pytest.mark.td("ST5")
def test_status_is_served_while_starting_and_while_exposed(fake_ollama, sidecar):
    ollama_ok(fake_ollama)
    starting = Gate(1, 15, 10, 1800, clock=FakeClock())

    def exposed(settings):
        return monitor_for(
            settings,
            lambda: list(PASSING_ADDRESSES),
            lambda address, port, timeout_s: (Outcome.CONNECTED, ""),
        )

    car = sidecar(fake_ollama.url, gate=starting, exposure=exposed)
    doc = get_status(car).json()
    assert doc["starting"] is True
    assert doc["slots"] == [
        {
            "state": "draining",
            "path": None,
            "model": None,
            "request_id": None,
            "started_at": None,
            "elapsed_s": None,
            "drain_remaining_s": 10.0,
        }
    ]
    assert doc["ollama"]["exposure"] == "exposed"
    assert doc["loaded_models"] == CAPTURED


# --- ST5: the line ------------------------------------------------------------------------------


def status_line(rid: str, body: bytes, *, client: str | None, status_: int, outcome: str) -> dict:
    return {
        "level": "DEBUG" if status_ == 200 else "ERROR",
        "event": "request",
        "request_id": rid,
        "method": "GET",
        "path": "/seriatim/status",
        "kind": "seriatim",
        "scope": "infer",
        "known": True,
        "client": client,
        "model": None,
        "outcome": outcome,
        "status": status_,
        "slot_end": "none",
        "wait_ms": None,
        "hold_ms": None,
        "bytes_in": 0,
        "bytes_out": len(body),
        "node": "node-a",
    }


@pytest.mark.td("ST5")
@pytest.mark.parametrize(("level", "logged"), [("DEBUG", True), ("INFO", False)])
def test_the_status_line_is_written_at_debug(level, logged, fake_ollama, sidecar, capsys):
    ollama_ok(fake_ollama)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], keys=KEYS, log_level=level)
    capsys.readouterr()
    resp = get_status(car, bearer(INFER), ("x-request-id", "st5-line"))
    assert resp.status_code == 200
    car.server.stop()  # joins the server thread: the line, if any, has been written
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "st5-line"]
    if not logged:
        assert lines == []
        return
    (line,) = lines
    del line["ts"]
    assert line == status_line(
        "st5-line", resp.content, client="client-a", status_=200, outcome="ok"
    )


@pytest.mark.td("ST5")
def test_a_failing_status_handler_is_a_500_logged_at_error(
    fake_ollama, sidecar, capsys, monkeypatch
):
    ollama_ok(fake_ollama)

    def broken(**kwargs: object) -> dict:
        raise RuntimeError("bug")

    monkeypatch.setattr(status_module, "build_status", broken)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], keys=KEYS, log_level="ERROR")
    capsys.readouterr()
    resp = get_status(car, bearer(ADMIN), ("x-request-id", "st5-500"))
    assert resp.status_code == 500
    car.server.stop()
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "st5-500"]
    (line,) = lines
    del line["ts"]
    assert line == status_line(
        "st5-500", resp.content, client="ops", status_=None, outcome="internal_error"
    )


@pytest.mark.td("ST5")
def test_the_status_client_has_two_connections_of_its_own(fake_ollama, sidecar):
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], health_probe_timeout_s=1.5)
    app: _Dispatcher = car.app
    client = app.status_client
    assert client is not None and client is not app.health_client and client is not app.client
    pool = client._transport._pool
    assert (pool._max_connections, pool._max_keepalive_connections) == (2, 2)
    timeout = client.timeout
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (1.5,) * 4
    assert str(client.base_url) == fake_ollama.url + "/"
    car.server.stop()
    assert client.is_closed
