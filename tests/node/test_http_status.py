"""`GET /seriatim/status` over real sockets (TD-slice-4a §2.3, ST5; REQ-17, REQ-5, REQ-22),
and its capacity report from S4b-4 (TD-slice-4b §2.5, CP2, K-CAP1's status part; REQ-16).

Auth and the route's rows (TD-slice-2 §4), the 200's headers and its document, the reads
through status's own client (a stalled Ollama, a full ungated pool, health beside a stalled
`/api/ps`), the quarantine and exposure, and the route's one line. Every status document a
test here makes is validated against the contract's `NodeStatus` at teardown
(`collect_status_bodies`).
"""

from __future__ import annotations

import concurrent.futures
import json
import socket
import threading
import time
from typing import Any

import httpx
import jsonschema
import pytest
import yaml
from harness import (
    CONTRACT_PATH,
    PASSING_ADDRESSES,
    PROBES,
    PROCESS_S,
    TIMING_BOUND_S,
    WAIT_S,
    FakeClock,
    Hold,
    collect_status_bodies,
    drip_body,
    drop_other_used,
    exchange_body,
    kcap1,
    log_lines,
    monitor_for,
    probe_case,
    probe_fixture_file,
    raw_connect,
    read_response,
    ready_gate,
    replay,
    sampler_for,
    stall_headers,
    status,
    timer_slack,
    unanswered,
    wait_for,
)

from seriatim_node import status as status_module
from seriatim_node.app import RequestLog, _Dispatcher
from seriatim_node.auth import new_key
from seriatim_node.capacity import GRACE_S, TIMED_OUT, CapacitySampler, Context, Measured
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
        assert doc["capacity"]["source"] == "none"  # the harness's replayed case (Appendix B)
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


@pytest.mark.td("ST5")
def test_status_serializes_a_holder_model_with_a_lone_surrogate(fake_ollama, sidecar, capsys):
    """#209: a `model` written as a lone surrogate escape is valid JSON, and `json.loads` keeps
    the surrogate, which UTF-8 can't encode. The holder shows it as U+FFFD, as Go reads it, so
    status still answers 200 while that request holds the slot; the chat's line names it the
    same way, and the body goes up unchanged."""
    hold = Hold()
    fake_ollama.script("POST", "/api/chat", hold)
    ollama_ok(fake_ollama)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0])
    body = b'{"model":"m\\ud800","messages":[]}'
    headers = {"x-request-id": "rid-surrogate"}
    held = in_background(httpx.post, car.url + "/api/chat", content=body, headers=headers)
    try:
        hold.wait_entered()
        resp = get_status(car)
        assert resp.status_code == 200
        (slot,) = resp.json()["slots"]
        assert (slot["state"], slot["model"]) == ("held", "m" + chr(0xFFFD))
    finally:
        hold.release()
    assert held.result(WAIT_S).status_code == 200
    (req,) = [r for r in fake_ollama.requests if r.raw_path == b"/api/chat"]
    assert req.body == body
    out: list[str] = []

    def chat_line() -> list[dict]:
        out.append(capsys.readouterr().out)
        return [d for d in log_lines("".join(out)) if d.get("request_id") == "rid-surrogate"]

    wait_for(chat_line)  # the line follows the reply's write
    (line,) = chat_line()
    assert line["model"] == "m" + chr(0xFFFD)


@pytest.mark.td("ST5")
def test_status_reads_beside_a_full_ungated_pool(fake_ollama, sidecar):
    """Every connection of the shared ungated client is held by an `/api/tags` the fake keeps
    open: status still answers at once, through its own client."""
    hold = Hold()
    fake_ollama.script("GET", "/api/tags", hold)
    ollama_ok(fake_ollama)
    car = sidecar(fake_ollama.url, gate=ready_gate()[0])
    # Filling the pool is setup, not the measurement, so it gets the process wait. Its 16
    # requests are written from this thread on raw sockets, which have no read deadline while
    # nobody reads them: a request whose client gave up first (an httpx client's WAIT_S read
    # timeout, #181) frees its upstream connection, and the pool could then never be full.
    # Only status's answer is timed.
    tags: list[socket.socket] = []
    client = httpx.Client(timeout=WAIT_S)  # made, with its TLS context, before the clock
    try:
        for _ in range(16):
            tags.append(raw_connect(car.port))
        for sock in tags:
            sock.sendall(b"GET /api/tags HTTP/1.1\r\nhost: sidecar\r\n\r\n")
        wait_for(lambda: hold.entered >= 16, PROCESS_S)  # the pool's 16 (new_ungated_client)
        try:
            started = time.perf_counter()
            resp = get_status(car, client=client)
            elapsed = time.perf_counter() - started
            assert resp.status_code == 200
            doc = resp.json()
            # The document says which read was slow if the time is over (#181).
            upstream = {k: doc.get(k) for k in ("ollama", "loaded_models", "loaded_models_error")}
            seen = {"elapsed": elapsed, **upstream}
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
        "scope": "any",  # TD-slice-4c §2.4: status needs any key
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


# --- CP2: the capacity report through the route (TD-slice-4b §2.5) -----------------------------


@pytest.fixture(scope="module")
def capacity_schema():
    contract = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    components = contract["components"]
    return jsonschema.Draft202012Validator(
        {**components["schemas"]["Capacity"], "components": components},
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )


# A GPU-shaped case of each kind, and `none`: each replayed through the real selection and probes.
CP2_CASES = [
    ("nvidia_a1.json", "two-devices-largest-24g"),
    ("nvidia_a1.json", "idle-24g"),
    ("apple.json", "metal-wired-unset-128g"),
    ("none.json", "no-nvidia-smi-linux"),
]


@pytest.mark.td("CP2")
@pytest.mark.td("K-CAP1")
@pytest.mark.td("AS30")
@pytest.mark.parametrize(("file", "name"), CP2_CASES, ids=[n for _, n in CP2_CASES])
def test_status_serves_the_replayed_report_to_every_key(
    file, name, fake_ollama, sidecar, capacity_schema
):
    """The fixture's report, the same for an `infer` and an `admin` key (S4b-R16: nothing is
    redacted), with the settings' context, valid against `Capacity` and keeping its
    arithmetic; and the two requests, within the cache's 5 s, show one `measured_at`. Each
    device row carries `other_used_bytes` by its rule (AS30, #134); the recorded `expected`
    predates it, so it is checked and dropped before the comparison."""
    ollama_ok(fake_ollama)
    recorded = probe_case(file, name)
    service = recorded["settings"]["ollama_service"]
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        keys=KEYS,
        capacity=lambda s: sampler_for(s, recorded),
        ollama_service=service,
        ollama_context_length=8192,
        ollama_kv_cache_type="q8_0",
        ollama_flash_attention="true",
    )
    infer = get_status(car, bearer(INFER)).json()["capacity"]
    admin = get_status(car, bearer(ADMIN)).json()["capacity"]
    assert infer == admin
    cases = json.loads((PROBES / file).read_text(encoding="utf-8"))["cases"]
    expected = cases[name]["expected"]
    assert all("other_used_bytes" in d for d in infer["devices"])
    assert {k: drop_other_used(infer)[k] for k in expected} == expected
    assert (infer["default_num_ctx"], infer["kv_cache_type"], infer["flash_attention"]) == (
        8192,
        "q8_0",
        True,
    )
    kcap1(infer, capacity_schema)


class HeldMeasure:
    """A measurement that blocks until released: the sampler gives up on it."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()

    def __call__(self, deadline: float) -> Measured:
        self.entered.set()
        self.release.wait(STALL_GUARD_S)
        return Measured("none")


STALL_GUARD_S = 30.0  # a held measurement gives up after this, so teardown can never hang


def held_sampler(measure: HeldMeasure):
    def build(settings) -> CapacitySampler:
        log = RequestLog(settings.log_level, settings.id)
        return CapacitySampler(measure, Context(), log, timeout_s=settings.capacity_probe_timeout_s)

    return build


@pytest.mark.td("CP2")
def test_a_held_probe_times_out_while_health_and_the_gate_go_on(fake_ollama, sidecar):
    """With the sampler held, status answers within `capacity_probe_timeout_s + GRACE_S` with
    `capacity probe timed out`; health answers at once with its reasons unchanged, and a
    gated request is admitted while the measurement runs (REQ-16: capacity is information)."""
    ollama_ok(fake_ollama)
    fake_ollama.script("POST", "/api/generate", status(200, b'{"done":true}'))
    measure = HeldMeasure()
    timeout_s = 0.5
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        capacity=held_sampler(measure),
        capacity_probe_timeout_s=timeout_s,
    )
    try:
        with httpx.Client(timeout=WAIT_S) as reader, httpx.Client(timeout=WAIT_S) as other:
            started = time.perf_counter()
            pending = in_background(get_status, car, client=reader)
            assert measure.entered.wait(WAIT_S)
            asked = time.perf_counter()
            health = other.get(car.url + "/seriatim/health")
            assert time.perf_counter() - asked < TIMING_BOUND_S
            assert health.status_code == 200 and health.json() == {"status": "ok"}
            generated = other.post(car.url + "/api/generate", json={"model": "m", "prompt": "p"})
            assert generated.status_code == 200
            assert generated.headers["x-seriatim-gate"] == "acquired"
            assert not pending.done()  # all of it while the measurement runs
            resp = pending.result(WAIT_S)
            elapsed = time.perf_counter() - started
    finally:
        measure.release.set()
    assert resp.status_code == 200
    assert elapsed < timeout_s + GRACE_S + TIMING_BOUND_S
    capacity = resp.json()["capacity"]
    assert (capacity["source"], capacity["error"]) == ("unavailable", TIMED_OUT)
    assert httpx.get(car.url + "/seriatim/health", timeout=WAIT_S).json() == {"status": "ok"}


@pytest.mark.td("CP2")
def test_a_held_probe_and_a_stalled_ollama_take_the_larger_bound_not_the_sum(fake_ollama, sidecar):
    """Ollama and the capacity are read at the same time (TD-slice-4b §2.5)."""
    fake_ollama.script("GET", "/api/version", stall_headers())
    fake_ollama.script("GET", "/api/ps", stall_headers())
    measure = HeldMeasure()
    timeout_s, probe_s = 0.5, 3.0  # the capacity's bound, 2.0 s with GRACE_S, and Ollama's
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        capacity=held_sampler(measure),
        capacity_probe_timeout_s=timeout_s,
        health_probe_timeout_s=probe_s,
    )
    larger = max(probe_s, timeout_s + GRACE_S)
    assert timeout_s + GRACE_S + probe_s > larger + TIMING_BOUND_S  # the sum is distinguishable
    try:
        with httpx.Client(timeout=WAIT_S) as client:
            started = time.perf_counter()
            resp = get_status(car, client=client)
            elapsed = time.perf_counter() - started
    finally:
        measure.release.set()
        fake_ollama.release.set()
    assert resp.status_code == 200
    assert larger - timer_slack() < elapsed < larger + TIMING_BOUND_S
    doc = resp.json()
    assert doc["capacity"]["error"] == TIMED_OUT  # the shorter bound's result, kept
    assert doc["loaded_models_error"] == "ollama unreachable"


@pytest.mark.td("CP2")
@pytest.mark.parametrize(("choice", "source"), [("auto", "nvidia-smi"), ("none", "none")])
def test_the_lifespans_own_sampler_follows_the_settings(
    choice, source, fake_ollama, sidecar, tmp_path
):
    """No sampler given: the lifespan builds it (TD-slice-4b §2.5) from the settings, over a
    `ReplayHost` of test mode's probe fixture, with the probe choice, the timeout and the
    context the settings name."""
    ollama_ok(fake_ollama)
    recorded = probe_case("nvidia_a1.json", "idle-24g")
    fixture = probe_fixture_file(tmp_path / "probe.json", recorded)
    car = sidecar(
        fake_ollama.url,
        gate=ready_gate()[0],
        capacity=lambda s: None,
        probe_fixture=fixture,
        capacity_probe=choice,
        capacity_probe_timeout_s=7.5,
        ollama_service=recorded["settings"]["ollama_service"],
        ollama_context_length=4096,
        ollama_kv_cache_type="f16",
        ollama_flash_attention="false",
    )
    capacity = get_status(car).json()["capacity"]
    assert capacity["source"] == source
    assert (
        capacity["default_num_ctx"],
        capacity["kv_cache_type"],
        capacity["flash_attention"],
    ) == (
        4096,
        "f16",
        False,
    )
    assert car.app.capacity._timeout_s == 7.5  # the setting, not another timeout
    fixture.unlink()  # read at each measurement: once the cache ages out, a ReplayError
    car.app.capacity._max_age_s = 0.0
    capacity = get_status(car).json()["capacity"]
    assert capacity["error"] == "capacity probe failed: ReplayError"
