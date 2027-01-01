"""The admin switch over real sockets (TD-slice-4c §2.6, §3; SPEC REQ-19a): S4c-2c's part.

The real sidecar on a loopback port, in front of `fake_ollama`, with an `infer`, a `control`
and an `admin` key, and a switch over its own temporary state directory, which `init-state`
has made online (`harness.online_switch`). Keys come from `new_key()`, never from a literal.
Each error body and health body is checked against the contract by `conftest.py`'s hook.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import functools
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import anyio
import anyio.to_thread
import httpcore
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
    log_lines,
    make_settings,
    monitor_for,
    passing_monitor,
    raw_connect,
    read_response,
    ready_gate,
    reserve_socket,
    status,
    timer_slack,
    wait_for,
)

from seriatim_node import state
from seriatim_node import status as st
from seriatim_node.admin import NO_PROBE_FOUND, AdminSwitch
from seriatim_node.app import (
    SWITCH_MEMORY_ONLY,
    SWITCH_NOT_DURABLE,
    SWITCH_NOT_WRITTEN,
    SWITCH_SAVED_UNCERTAIN,
    RequestLog,
    create_app,
)
from seriatim_node.auth import new_key
from seriatim_node.config import Settings
from seriatim_node.exposure import Address, ExposureMonitor, Outcome
from seriatim_node.gate import Gate, Lease

VERSION_OK = status(200, b'{"version":"0.40.16"}', [(b"content-type", b"application/json")])
OK = status(200, b'{"ok":true}', [(b"content-type", b"application/json")])
CHAT = b'{"model":"m","messages":[]}'
PS_EMPTY = status(200, b'{"models":[]}', [(b"content-type", b"application/json")])
PS_ONE = status(
    200, b'{"models":[{"name":"m:1","model":"m:1"}]}', [(b"content-type", b"application/json")]
)
OFFLINE = "/seriatim/admin/offline"
ONLINE = "/seriatim/admin/online"


@dataclass(frozen=True)
class Keys:
    infer: str
    control: str
    admin: str

    @property
    def tables(self) -> list[tuple[str, str, str]]:
        return [
            ("client-a", "infer", self.infer),
            ("hand", "control", self.control),
            ("ops", "admin", self.admin),
        ]


@pytest.fixture
def keys() -> Keys:
    return Keys(new_key(), new_key(), new_key())


def auth(key: str) -> dict[str, str]:
    return {"authorization": f"Bearer {key}"}


def call(car, method: str, path: str, rid: str, key: str | None, content: bytes | None = None):
    headers = {"x-request-id": rid} | (auth(key) if key is not None else {})
    return httpx.request(method, car.url + path, headers=headers, content=content, timeout=WAIT_S)


class Log:
    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self.capsys = capsys
        self.text = ""
        capsys.readouterr()

    def read(self) -> str:
        out, err = self.capsys.readouterr()
        self.text += out + err
        return self.text

    def line(self, rid: str) -> dict:
        wait_for(lambda: any(d["request_id"] == rid for d in log_lines(self.read())))
        (found,) = [d for d in log_lines(self.text) if d["request_id"] == rid]
        return found


def started(car_factory, fake_ollama, keys: Keys, **kw):
    gate, _ = ready_gate()
    car = car_factory(fake_ollama.url, gate=gate, keys=keys.tables, **kw)
    return car, gate


# --- AS1, AS2, AS18: what offline refuses and what it serves ---


@pytest.mark.td("AS23")
@pytest.mark.td("AS26")
def test_the_running_app_unloads_on_offline_and_its_light_reaches_red(
    fake_ollama, sidecar, keys, contract_schemas
):
    """The lifespan wires the unloader in (TD-slice-4c §2.3): `offline`'s 200 is yellow at
    once, status reaches red once `/api/ps` reads empty, and `online` turns it green."""
    empty = status(200, b'{"models":[]}', [(b"content-type", b"application/json")])
    fake_ollama.script("GET", "/api/ps", empty)
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    # #313: the operator's `cpu-only` declares no GPU; `auto` finding none stays yellow.
    car, _ = started(sidecar, fake_ollama, keys, capacity_probe="cpu-only")
    assert car.app.admin.no_gpu
    resp = call(car, "POST", OFFLINE, "as23-off", keys.control)
    assert resp.status_code == 200
    contract_schemas["AdminState"].validate(resp.json())
    assert (resp.json()["light"], resp.json()["light_reason"]) == ("yellow", "unloading models")

    def light() -> dict:
        doc = call(car, "GET", "/seriatim/status", "as23-st", keys.control).json()
        return doc["admin_state"]

    wait_for(lambda: light()["light"] == "red")
    assert light()["cleared_at"] is not None
    assert any(r.raw_path == b"/api/ps" for r in fake_ollama.requests)
    # AS26 (#314): a local client loads a model after red, before the 30 s re-check. Status
    # reads the list itself, so it answers yellow beside it, never red.
    one = status(
        200, b'{"models":[{"name":"m:1","model":"m:1"}]}', [(b"content-type", b"application/json")]
    )
    fake_ollama.script("GET", "/api/ps", one)
    doc = call(car, "GET", "/seriatim/status", "as26-st", keys.control).json()
    assert doc["loaded_models"]
    shown = doc["admin_state"]
    assert (shown["light"], shown["light_reason"], shown["cleared_at"]) == (
        "yellow",
        "unloading models",
        None,
    )
    contract_schemas["NodeStatus"].validate(doc)
    # The client drops it before the re-check: still yellow, until the re-check confirms.
    fake_ollama.script("GET", "/api/ps", empty)
    assert light()["light"] == "yellow"
    again = call(car, "POST", OFFLINE, "as26-off", keys.control).json()
    assert (again["light"], again["light_reason"]) == ("yellow", "unloading models")
    resp = call(car, "POST", ONLINE, "as23-on", keys.control)
    assert (resp.json()["light"], resp.json()["cleared_at"]) == ("green", None)


@pytest.mark.td("AS34")
def test_the_running_app_re_checks_red_at_the_configured_interval(fake_ollama, sidecar, keys):
    """S4c-3d: the lifespan builds the switch with `SERIATIM_NODE_UNLOAD_RECHECK_S`, so
    while red the unloader reads `/api/ps` again after that many seconds, not the 30 s
    default (TD-slice-4c §2.3, §6)."""
    fake_ollama.script("GET", "/api/ps", PS_EMPTY)
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car, _ = started(sidecar, fake_ollama, keys, capacity_probe="cpu-only", unload_recheck_s=5)
    admin = car.app.admin
    assert admin.recheck_s == 5.0
    # #341 F2, round 2 F1: both ends are stamped in the worker itself, on its loop: the
    # start of the red wait, and each of its own `/api/ps` reads (only the worker calls
    # `_ps`; status reads the list by its own route). Neither depends on when this thread
    # next looks, so a loaded CI host can neither fail a right interval nor pass a wrong one.
    real_sleep, real_ps = admin._sleep, admin._ps
    # Each red wait records when it starts and how many reads came before it.
    red_waits: list[tuple[float, int]] = []
    ps_reads: list[float] = []

    async def timed_sleep(seconds: float) -> None:
        if seconds == admin.recheck_s:
            red_waits.append((time.monotonic(), len(ps_reads)))
        await real_sleep(seconds)

    async def timed_ps() -> list[str]:
        ps_reads.append(time.monotonic())
        return await real_ps()

    admin._sleep = timed_sleep
    admin._ps = timed_ps
    call(car, "POST", OFFLINE, "as34-off", keys.control)

    def light() -> str:
        return call(car, "GET", "/seriatim/status", "as34-st", keys.control).json()["admin_state"][
            "light"
        ]

    wait_for(lambda: light() == "red")
    wait_for(lambda: red_waits)
    start, before = red_waits[0]
    # The re-check is the worker's first read after the red wait starts, found by order:
    # Windows' 15.6 ms clock can stamp the read that saw the list empty with the wait's
    # own start (run 50150986894), so a time comparison would take that read. 30 s (the
    # default) would time this out.
    wait_for(lambda: len(ps_reads) > before, timeout=5 + WAIT_S)
    recheck = ps_reads[before]
    # asyncio runs a timer that is due within one clock tick (`time.get_clock_info
    # ("monotonic").resolution`, 15.6 ms on Windows) early, so "not before" means not
    # before 5 s less that tick (run 50142146264 measured 4.985 s on Windows).
    tick = time.get_clock_info("monotonic").resolution
    assert 5 - tick <= recheck - start <= 5 + WAIT_S
    assert light() == "red"


@pytest.mark.td("AS23")
@pytest.mark.parametrize("probe", ["auto", "nvidia-smi", "apple-metal", "none"])
def test_only_cpu_only_declares_a_node_without_a_gpu(fake_ollama, sidecar, keys, probe):
    """#313: `auto` finding no probe is no word that the node has no GPU, nor is a pinned
    `none`, which only turns the probe off (#317 F2), so the lifespan leaves the switch to
    judge a reading; only `cpu-only` is."""
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car, _ = started(sidecar, fake_ollama, keys, capacity_probe=probe)
    assert car.app.admin.no_gpu is False


@pytest.mark.td("AS23")
@pytest.mark.parametrize("probe", ["auto", "none"])
def test_the_running_app_without_a_no_gpu_declaration_stays_yellow(
    fake_ollama, sidecar, keys, probe
):
    """#313: the running app on `auto`, whose sampler replays the `none` case (no probe
    found), or with a pinned `none`, which turns the probe off on a node that may have a
    GPU (#317 F2), never turns red on the empty list: the light names `cpu-only`."""
    fake_ollama.script("GET", "/api/ps", PS_EMPTY)
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car, _ = started(sidecar, fake_ollama, keys, capacity_probe=probe)
    car.app.admin.unified_memory = False  # as a Linux or Windows node, on any test host
    call(car, "POST", OFFLINE, "as23-auto-off", keys.control)

    def light() -> dict:
        return call(car, "GET", "/seriatim/status", "as23-auto-st", keys.control).json()[
            "admin_state"
        ]

    reason = f"unload failed: GPU memory not confirmed free: {NO_PROBE_FOUND}"
    wait_for(lambda: light()["light_reason"] == reason)
    assert (light()["light"], light()["cleared_at"]) == ("yellow", None)


async def _new_red(admin: AdminSwitch) -> None:
    """Online, then offline again, inside the app's loop: the unloader reaches a red of
    the new period, a different mark from the last one's. By the control key's id, so a
    later `offline` with that key is a no-op."""
    await admin.set_online("hand")
    await admin.set_offline(None, "hand")
    with anyio.fail_after(WAIT_S):
        while admin.light().light != "red":
            await anyio.sleep(0.01)


def _red_twice(fake_ollama, sidecar, keys):
    """A sidecar offline and red, with status's read and its `admin_state`."""
    fake_ollama.script("GET", "/api/ps", PS_EMPTY)
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car, _ = started(
        sidecar, fake_ollama, keys, health_probe_timeout_s=10, capacity_probe="cpu-only"
    )
    call(car, "POST", OFFLINE, "as26-red-off", keys.control)

    def shown() -> dict:
        return call(car, "GET", "/seriatim/status", "as26-red-st", keys.control).json()

    wait_for(lambda: shown()["admin_state"]["light"] == "red")
    return car, shown


@pytest.mark.td("AS26")
def test_a_red_reached_before_status_reads_ps_is_dropped_by_its_listing(
    fake_ollama, sidecar, keys, monkeypatch
):
    """#316 F1: status has begun, but a new red comes before its `/api/ps` read starts. The
    mark is taken as that read begins, so a listing drops that red: the answer and an
    immediate no-op `offline` are both yellow while the model may still be loaded."""
    car, shown = _red_twice(fake_ollama, sidecar, keys)
    admin = car.app.admin
    original = st.read_ollama

    async def red_first(client, timeout_s, before_ps=None):
        await _new_red(admin)
        fake_ollama.script("GET", "/api/ps", PS_ONE)
        return await original(client, timeout_s, before_ps)

    monkeypatch.setattr(st, "read_ollama", red_first)
    doc = shown()
    revision = doc["admin_state"]["revision"]
    monkeypatch.setattr(st, "read_ollama", original)
    assert doc["loaded_models"]
    assert (doc["admin_state"]["light"], doc["admin_state"]["light_reason"]) == (
        "yellow",
        "unloading models",
    )
    again = call(car, "POST", OFFLINE, "as26-red-again", keys.control).json()
    assert again["revision"] == revision  # a no-op
    assert (again["light"], again["light_reason"]) == ("yellow", "unloading models")


@pytest.mark.td("AS26")
def test_a_red_reached_while_status_reads_is_kept_but_never_shown_beside_a_model(
    fake_ollama, sidecar, keys, monkeypatch
):
    """#316 self-review 1 and 5: a new red comes while status's `/api/ps` read is out, after
    its mark. That answer is yellow beside the list, but the red, which the list may
    predate, stands: the next read listing nothing shows it with its own `cleared_at`."""
    car, shown = _red_twice(fake_ollama, sidecar, keys)
    admin = car.app.admin
    original = st.read

    async def red_meanwhile(client, path):
        if path == st.PS_PATH:
            await _new_red(admin)
            fake_ollama.script("GET", "/api/ps", PS_ONE)
        return await original(client, path)

    monkeypatch.setattr(st, "read", red_meanwhile)
    doc = shown()
    monkeypatch.setattr(st, "read", original)
    red = admin.light()
    assert red.light == "red"
    assert doc["loaded_models"]
    assert (doc["admin_state"]["light"], doc["admin_state"]["light_reason"]) == (
        "yellow",
        "unloading models",
    )
    fake_ollama.script("GET", "/api/ps", PS_EMPTY)
    kept = shown()["admin_state"]
    assert (kept["light"], kept["cleared_at"]) == ("red", red.cleared_at)


@pytest.mark.td("AS1")
@pytest.mark.td("AS18")
def test_offline_refuses_new_gated_work_before_its_body_and_online_restores(
    fake_ollama, sidecar, keys, capsys, contract_schemas
):
    fake_ollama.script("POST", "/api/chat", OK)
    fake_ollama.script("POST", "/api/create", OK)
    fake_ollama.script("POST", "/api/new-feature", OK)
    car, gate = started(sidecar, fake_ollama, keys)
    log = Log(capsys)
    resp = call(car, "POST", OFFLINE, "as1-off", keys.control, b'{"reason":"maintenance"}')
    assert resp.status_code == 200
    contract_schemas["AdminState"].validate(resp.json())
    assert resp.json()["offline"] is True
    # A gated request whose body never arrives is refused at once: the body is never read.
    with raw_connect(car.port) as sock:
        sock.sendall(
            b"POST /api/chat HTTP/1.1\r\nHost: x\r\nX-Request-Id: as1-nobody\r\n"
            b"Authorization: Bearer " + keys.infer.encode() + b"\r\n"
            b"Content-Length: 100\r\n\r\n"
        )
        got = read_response(sock)
    assert got.status == 503
    assert got.header("x-seriatim-gate") == ["refused"]
    assert got.header("connection") == ["close"]
    doc = json.loads(got.body)
    assert (doc["error_code"], doc["retryable"], doc["replay_safe"]) == (
        "NODE_OFFLINE",
        False,
        True,
    )
    line = log.line("as1-nobody")
    assert (line["outcome"], line["status"], line["slot_end"]) == ("offline", 503, "none")
    assert line["wait_ms"] is None  # no gate was asked (TD-slice-1 §2.3; #237 F20)
    # AS18: gated admin routes and unknown endpoints are refused the same way.
    for i, path in enumerate(("/api/create", "/api/new-feature")):
        send = functools.partial(call, car, "POST", path, f"as18-{i}", keys.admin, b"{}")
        resp = refused(send, f"as18-{i}")
        assert resp.status_code == 503 and resp.json()["error_code"] == "NODE_OFFLINE", path
    # Nothing reached Ollama but the unloader's own `/api/ps` reads (TD-slice-4c §2.3).
    assert [r for r in fake_ollama.requests if (r.method, r.raw_path) != ("GET", b"/api/ps")] == []
    assert all_free(gate)
    resp = call(car, "POST", ONLINE, "as1-on", keys.control)
    assert resp.status_code == 200 and resp.json()["offline"] is False
    resp = call(car, "POST", "/api/chat", "as1-after", keys.infer, CHAT)
    assert resp.status_code == 200
    assert resp.headers.get_list("x-seriatim-gate") == ["acquired"]
    log.line("as1-after")  # written after the reply: wait, so it lands inside this test's capture


@pytest.mark.td("AS1")
def test_a_request_admitted_before_offline_finishes_with_200(fake_ollama, sidecar, keys, capsys):
    """AS1's admitted half (#237 F4): a request admitted before `offline` is published keeps
    its slot and finishes with 200; a later one gets `NODE_OFFLINE`, not busy."""
    hold = Hold()
    fake_ollama.script("POST", "/api/chat", hold)
    car, gate = started(sidecar, fake_ollama, keys)
    log = Log(capsys)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    held = pool.submit(call, car, "POST", "/api/chat", "as1-held", keys.infer, CHAT)
    pool.shutdown(wait=False)
    hold.wait_entered()
    resp = call(car, "POST", OFFLINE, "as1-off-held", keys.control)
    assert resp.status_code == 200 and resp.json()["offline"] is True
    resp = refused_chat(car, "as1-later", keys.infer)
    assert resp.status_code == 503 and resp.json()["error_code"] == "NODE_OFFLINE"
    assert resp.headers.get_list("x-seriatim-gate") == ["refused"]
    assert not held.done()
    hold.release()
    first = held.result(WAIT_S)
    assert first.status_code == 200
    assert first.headers.get_list("x-seriatim-gate") == ["acquired"]
    wait_for(lambda: all_free(gate))
    assert hold.entered == 1
    log.line("as1-held")  # written after the reply, as above


@pytest.mark.td("AS2")
@pytest.mark.td("AS18")
def test_ungated_routes_and_seriatim_routes_are_served_while_offline(fake_ollama, sidecar, keys):
    fake_ollama.script("GET", "/api/tags", OK)
    fake_ollama.script("POST", "/api/pull", OK)
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    fake_ollama.script("GET", "/api/ps", status(200, b'{"models":[]}', []))
    car, _ = started(sidecar, fake_ollama, keys)
    assert call(car, "POST", OFFLINE, "as2-off", keys.admin).status_code == 200
    resp = call(car, "GET", "/api/tags", "as2-tags", keys.infer)
    assert resp.status_code == 200 and resp.headers.get_list("x-seriatim-gate") == ["ungated"]
    resp = call(car, "POST", "/api/pull", "as2-pull", keys.admin, b'{"model":"m"}')
    assert resp.status_code == 200 and resp.headers.get_list("x-seriatim-gate") == ["ungated"]
    resp = call(car, "GET", "/seriatim/status", "as2-status", keys.infer)
    assert resp.status_code == 200 and resp.json()["admin_state"]["offline"] is True
    resp = call(car, "GET", "/seriatim/health", "as2-health", None)
    assert resp.status_code == 503  # AS31 checks its body


# --- AS20, AS21: the bodies and the scopes ---


BAD_BODIES = [
    json.dumps({"reason": "x" * 201}).encode(),
    b'{"reason":""}',
    b'{"reason":"a\\u0007b"}',
    b'{"reason":"a\\nb"}',
    b'{"reason":"a\\u00a0b"}',
    b'{"reason":"a\\u200bb"}',
    b'{"reason":"a\\ud800b"}',
    b'{"reason":5}',
    b'{"reason":',
    b"[]",
    b'{"why":"x"}',
    b"\xff\xfe",
    b'{"reason":"\\u0007","reason":"ok"}',  # a repeated key, as the state file refuses
]
GOOD_BODIES = [
    (json.dumps({"reason": "x" * 200}).encode(), "x" * 200),
    ('{"reason":"Wartung é ✓ ±"}'.encode(), "Wartung é ✓ ±"),
    # the limits' edges (#237 F23): 200 characters, not bytes, and a body of exactly 4 KiB
    (json.dumps({"reason": "é" * 200}, ensure_ascii=False).encode(), "é" * 200),
    (b'{"reason":"edge"}'.ljust(4096), "edge"),
    (None, None),
    (b"{}", None),
    (b'{"reason":null}', None),
]


@pytest.mark.td("AS20")
@pytest.mark.td("AS33")
def test_the_switch_bodies(fake_ollama, sidecar, keys, capsys, contract_schemas):
    car, _ = started(sidecar, fake_ollama, keys)
    log = Log(capsys)
    resp = call(car, "POST", OFFLINE, "as20-infer", keys.infer)
    assert resp.status_code == 403 and resp.json()["error_code"] == "FORBIDDEN_SCOPE"
    assert resp.json()["error"] == "this route needs the control scope"
    for i, body in enumerate(BAD_BODIES):
        resp = call(car, "POST", OFFLINE, f"as20-bad-{i}", keys.admin, body)
        assert resp.status_code == 400, body
        assert resp.json()["error_code"] == "BAD_REQUEST_BODY", body
    for i, (body, reason) in enumerate(GOOD_BODIES):
        resp = call(car, "POST", OFFLINE, f"as20-good-{i}", keys.admin, body)
        assert resp.status_code == 200, body
        contract_schemas["AdminState"].validate(resp.json())
        assert resp.json()["reason"] == reason, body
    for i, body in enumerate((b"{}", b'{"reason":null}', b"x")):
        resp = call(car, "POST", ONLINE, f"as20-online-{i}", keys.admin, body)
        assert resp.status_code == 400 and resp.json()["error_code"] == "BAD_REQUEST_BODY", body
    # A declared length over 4 KiB is refused before its body is read, which a Windows client
    # can also see as #122's reset (run 50438086106, WinError 10053): `refused` retries only
    # that, each attempt with its own id.
    large: list[str] = []

    def send_large() -> httpx.Response:
        large.append(f"as20-large-{len(large)}")
        return call(car, "POST", OFFLINE, large[-1], keys.admin, b" " * 4097)

    resp = refused(send_large, "as20-large")
    assert resp.status_code == 413 and resp.json()["error_code"] == "BODY_TOO_LARGE"
    # chunked, with no declared length: refused once more than 4 KiB has arrived. The 413 goes
    # out with the rest of the body unread, so a Windows client can see #122's reset instead;
    # `refused` retries only that. Each attempt has its own id, and the answered one's log line
    # is checked below.
    chunked: list[str] = []

    def send_chunked() -> httpx.Response:
        chunked.append(f"as20-chunked-{len(chunked)}")
        return httpx.post(
            car.url + OFFLINE,
            headers={"x-request-id": chunked[-1]} | auth(keys.admin),
            content=iter([b" " * 3000, b" " * 3000]),
            timeout=WAIT_S,
        )

    resp = refused(send_chunked, "as20-chunked")
    assert resp.status_code == 413 and resp.json()["error_code"] == "BODY_TOO_LARGE"
    assert call(car, "POST", ONLINE, "as20-on", keys.admin).status_code == 200
    # AS33's route half: the refusals are at INFO with the request's method; the 400 and 413
    # are `rejected`, and the 403 keeps auth's own `forbidden` (TD-slice-2 §2.4).
    for rid, outcome in (
        ("as20-infer", "forbidden"),
        ("as20-bad-0", "rejected"),
        (large[-1], "rejected"),
        (chunked[-1], "rejected"),
    ):
        line = log.line(rid)
        assert (line["outcome"], line["level"], line["method"]) == (outcome, "INFO", "POST")
    # `bytes_in` is the body bytes read: none for the 403, all of a refused body.
    assert log.line("as20-infer")["bytes_in"] == 0
    assert log.line("as20-bad-0")["bytes_in"] == len(BAD_BODIES[0])
    # A 200 is `ok` at INFO with its method (§2.6).
    for rid, size in (("as20-good-0", len(GOOD_BODIES[0][0] or b"")), ("as20-on", 0)):
        line = log.line(rid)
        assert (line["outcome"], line["level"], line["method"], line["status"]) == (
            "ok",
            "INFO",
            "POST",
            200,
        )
        assert line["bytes_in"] == size


@pytest.mark.td("AS20")
def test_a_lower_configured_body_limit_caps_the_switch(fake_ollama, sidecar, keys, capsys):
    # Both caps apply (#237 F24): with REQ-20's limit at 1024, a 2048-byte body is refused
    # in both forms and the switch is not changed; a body of exactly 1024 bytes is accepted.
    car, _ = started(sidecar, fake_ollama, keys, max_body_bytes=1024)
    log = Log(capsys)
    body = b'{"reason":"too big"}'.ljust(2048)
    # The declared-length refusal can reach a Windows client as #122's reset too (run
    # 50438086106), so it goes through `refused`, each attempt with its own id.
    declared: list[str] = []

    def send_declared() -> httpx.Response:
        declared.append(f"as20-cfg-declared-{len(declared)}")
        return call(car, "POST", OFFLINE, declared[-1], keys.admin, body)

    resp = refused(send_declared, "as20-cfg-declared")
    assert resp.status_code == 413 and resp.json()["error_code"] == "BODY_TOO_LARGE"
    assert log.line(declared[-1])["bytes_in"] == 0  # refused from its declared length
    # Chunked: the 413 goes out before the chunked terminator is read, so a Windows client
    # can see #122's reset instead; `refused` retries only that, as `test_the_switch_bodies`
    # does. Each attempt has its own id.
    chunked: list[str] = []

    def send_chunked() -> httpx.Response:
        chunked.append(f"as20-cfg-chunked-{len(chunked)}")
        return httpx.post(
            car.url + OFFLINE,
            headers={"x-request-id": chunked[-1]} | auth(keys.admin),
            content=iter([body[:1000], body[1000:]]),
            timeout=WAIT_S,
        )

    resp = refused(send_chunked, "as20-cfg-chunked")
    assert resp.status_code == 413 and resp.json()["error_code"] == "BODY_TOO_LARGE"
    status = call(car, "GET", "/seriatim/status", "as20-cfg-status", keys.admin).json()
    assert status["admin_state"]["offline"] is False
    resp = call(car, "POST", OFFLINE, "as20-cfg-edge", keys.admin, b'{"reason":"e"}'.ljust(1024))
    assert resp.status_code == 200 and resp.json()["reason"] == "e"


@pytest.mark.td("AS20")
@pytest.mark.td("AS33")
def test_a_switch_body_that_never_finishes_gets_408(fake_ollama, sidecar, keys, capsys):
    car, _ = started(sidecar, fake_ollama, keys, body_timeout_s=0.5)
    log = Log(capsys)
    with raw_connect(car.port) as sock:
        sock.sendall(
            b"POST /seriatim/admin/offline HTTP/1.1\r\nHost: x\r\nX-Request-Id: as20-slow\r\n"
            b"Authorization: Bearer " + keys.admin.encode() + b"\r\n"
            b"Content-Length: 20\r\n\r\n{"
        )
        got = read_response(sock)
    assert got.status == 408
    assert json.loads(got.body)["error_code"] == "REQUEST_BODY_TIMEOUT"
    line = log.line("as20-slow")
    assert (line["outcome"], line["level"], line["status"], line["bytes_in"]) == (
        "rejected",
        "INFO",
        408,
        1,
    )
    assert (
        call(car, "GET", "/seriatim/status", "as20-after", keys.admin).json()["admin_state"][
            "offline"
        ]
        is False
    )


@pytest.mark.td("AS21")
@pytest.mark.td("AS32")
def test_a_control_key_uses_the_switch_redacted(fake_ollama, sidecar, keys, contract_schemas):
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car, _ = started(sidecar, fake_ollama, keys)
    resp = call(car, "POST", OFFLINE, "as21-off", keys.control, b'{"reason":"hand-over"}')
    assert resp.status_code == 200
    doc = resp.json()
    contract_schemas["AdminState"].validate(doc)
    assert (doc["offline"], doc["reason"], doc["changed_by"]) == (True, None, None)
    for key, shown in ((keys.infer, False), (keys.control, False), (keys.admin, True)):
        admin_state = call(car, "GET", "/seriatim/status", "as32", key).json()["admin_state"]
        want = ("hand-over", "hand") if shown else (None, None)
        assert (admin_state["reason"], admin_state["changed_by"]) == want
    resp = call(car, "POST", OFFLINE, "as32-admin", keys.admin, b'{"reason":"hand-over"}')
    assert (resp.json()["reason"], resp.json()["changed_by"]) == ("hand-over", "ops")
    resp = call(car, "POST", ONLINE, "as21-on", keys.control)
    assert resp.status_code == 200 and resp.json()["offline"] is False
    assert resp.json()["changed_by"] is None


# --- AS31: health ---


@pytest.mark.td("AS31")
def test_health_while_offline(fake_ollama, sidecar, keys):
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    car, _ = started(sidecar, fake_ollama, keys)
    assert (
        call(car, "POST", OFFLINE, "as31-off", keys.admin, b'{"reason":"secret"}').status_code
        == 200
    )
    resp = call(car, "GET", "/seriatim/health", "as31-h1", None)
    assert resp.status_code == 503
    assert resp.json() == {"status": "offline", "reasons": ["offline_admin"]}
    assert b"secret" not in resp.content
    fake_ollama.script("GET", "/api/version", status(500, b"", []))
    resp = call(car, "GET", "/seriatim/health", "as31-h2", None)
    assert resp.json() == {"status": "offline", "reasons": ["ollama_bad_response", "offline_admin"]}


# --- AS7, AS8, AS16: the route's 500 ---


@pytest.mark.td("AS16")
def test_a_missing_state_directory_in_production_gives_500_naming_the_install_step(
    fake_ollama, sidecar, keys, tmp_path, capsys
):
    """The switch in production mode over a directory that is gone after its start: the write
    is `FailedBefore` with `NO_DIRECTORY`, the 500 names the install step, the node stays as
    it was, and the line is `internal_error` at `ERROR`."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"

    def production(_settings) -> AdminSwitch:
        switch = AdminSwitch(
            directory, test_mode=False, load=lambda d, **kw: state.load(d, test_mode=True)
        )
        switch.start()
        (directory / "node-state.json").unlink()
        directory.rmdir()
        return switch

    car, _ = started(sidecar, fake_ollama, keys, admin=production)
    log = Log(capsys)
    resp = call(car, "POST", OFFLINE, "as16-500", keys.admin)
    assert resp.status_code == 500
    assert resp.json()["error_code"] == "INTERNAL"
    assert resp.json()["error"] == state.NO_DIRECTORY
    line = log.line("as16-500")
    assert (line["outcome"], line["level"]) == ("internal_error", "ERROR")
    assert car.app.admin.offline is False


@pytest.mark.td("AS7")
@pytest.mark.td("AS8")
def test_a_failed_write_gives_500_with_no_path(fake_ollama, sidecar, keys, monkeypatch):
    """The route's half of AS7 and AS8: a write that fails before the rename leaves the node
    as it was, and one after it publishes; both answer 500 `INTERNAL` without the OS error,
    which may name a path."""
    car, _ = started(sidecar, fake_ollama, keys)
    switch = car.app.admin
    monkeypatch.setattr(switch, "_write", lambda new: state.FailedBefore("open /x/y: EIO"))
    resp = call(car, "POST", OFFLINE, "as7", keys.admin)
    assert resp.status_code == 500 and "/x/y" not in resp.text
    assert resp.json()["error"] == SWITCH_NOT_WRITTEN
    assert switch.offline is False
    monkeypatch.setattr(switch, "_write", lambda new: state.FailedAfter("fsync /x: EIO"))
    resp = call(car, "POST", OFFLINE, "as8", keys.admin)
    assert resp.status_code == 500 and "/x" not in resp.text
    assert resp.json()["error"] == SWITCH_NOT_DURABLE
    assert switch.offline is True and switch.persisted is False


def switch_over(directory, fs=None):
    """A test-mode switch over `directory` (production refuses tmp_path's parents; the
    refusal and the gone-directory branches are the same in both modes)."""

    def make(_settings) -> AdminSwitch:
        switch = AdminSwitch(directory, test_mode=True, fs=fs or state.REAL_FS)
        switch.start()
        return switch

    return make


@pytest.mark.td("AS16")
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership")
def test_a_refused_directory_tells_the_caller_to_repair_and_re_send_offline(
    fake_ollama, sidecar, keys, tmp_path
):
    """#237 F12: an online node whose directory the switch refuses. `offline` takes effect
    in memory only, and its 500 says to put the directory right and re-send `offline` before
    any restart, because a start after the repair reads the old, online file. `online` there
    then says the node stays as it was but its saved state may not match (#237 F15): the
    file says online while the node is offline. Neither names the path."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    car, _ = started(sidecar, fake_ollama, keys, admin=switch_over(directory))
    os.chmod(directory, 0o707)  # nosec B103 # a too-open directory, which the switch refuses
    try:
        resp = call(car, "POST", OFFLINE, "as16-refused", keys.admin)
        assert resp.status_code == 500 and resp.json()["error_code"] == "INTERNAL"
        assert resp.json()["error"] == SWITCH_MEMORY_ONLY
        assert str(tmp_path) not in resp.text
        assert car.app.admin.offline is True and car.app.admin.persisted is False
        resp = call(car, "POST", ONLINE, "as16-refused-online", keys.admin)
        assert resp.status_code == 500 and resp.json()["error"] == SWITCH_SAVED_UNCERTAIN
        assert car.app.admin.offline is True
    finally:
        os.chmod(directory, 0o700)
    assert state.load(directory, test_mode=True).offline is False  # hence the re-send
    resp = call(car, "POST", OFFLINE, "as16-resent", keys.admin)
    assert resp.status_code == 200
    assert state.load(directory, test_mode=True).offline is True


class ChmodDuringWrite(state.RealFs):
    """Gives the directory group bits as the temporary file is opened, so the second check
    refuses it after the rename (#243 F1; as `test_admin.py`'s, kept here for pr-size)."""

    def __init__(self, sdir) -> None:
        self.sdir, self.armed = sdir, False

    def open_excl(self, path, mode):
        fd = super().open_excl(path, mode)
        if self.armed:
            self.armed = False
            os.chmod(self.sdir, 0o770)  # nosec B103 # the change the second check must catch
        return fd


@pytest.mark.td("AS16")
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership")
def test_a_late_online_refusal_says_the_saved_state_may_not_match(
    fake_ollama, sidecar, keys, tmp_path
):
    """#237 F15: `online` refused after the rename leaves the node offline while the file
    may say online. The 500 must not say the node simply stays as it was: it says the saved
    state may not match and a restart may not keep the node as it is, to put the directory
    right and re-send before any restart, and names no path. The re-send of `offline` then
    writes over the online file."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    fs = ChmodDuringWrite(directory)
    car, _ = started(sidecar, fake_ollama, keys, admin=switch_over(directory, fs))
    assert call(car, "POST", OFFLINE, "as16-late-off", keys.admin).status_code == 200
    assert car.app.admin.persisted is True  # a persisted offline to start from
    fs.armed = True
    try:
        resp = call(car, "POST", ONLINE, "as16-late-on", keys.admin)
        assert resp.status_code == 500 and resp.json()["error_code"] == "INTERNAL"
        assert resp.json()["error"] == SWITCH_SAVED_UNCERTAIN
        assert str(tmp_path) not in resp.text
        assert car.app.admin.offline is True and car.app.admin.persisted is False
    finally:
        os.chmod(directory, 0o700)
    assert state.load(directory, test_mode=True).offline is False  # the file says online
    resp = call(car, "POST", OFFLINE, "as16-late-resent", keys.admin)
    assert resp.status_code == 200
    assert state.load(directory, test_mode=True).offline is True


class MovedAwayOnOpen(state.RealFs):
    """The directory is moved away as the temporary file is opened (#243 F17; as
    `test_admin.py`'s, kept here so this PR stays within pr-size's file limit)."""

    def __init__(self, sdir) -> None:
        self.sdir, self.armed = sdir, False

    def open_excl(self, path, mode):
        if self.armed:
            self.armed = False
            os.rename(self.sdir, self.sdir.with_name("moved"))
        return super().open_excl(path, mode)


@pytest.mark.td("AS16")
def test_a_directory_gone_during_the_write_gives_500_naming_the_install_step(
    fake_ollama, sidecar, keys, tmp_path
):
    """#237 F12: the switch answers `NO_DIRECTORY` with the failed write's cause after it;
    the 500 keeps the install instruction and drops the cause, which may name a path."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    fs = MovedAwayOnOpen(directory)
    car, _ = started(sidecar, fake_ollama, keys, admin=switch_over(directory, fs))
    fs.armed = True
    resp = call(car, "POST", OFFLINE, "as16-gone", keys.admin)
    assert resp.status_code == 500
    assert resp.json()["error"] == state.NO_DIRECTORY
    assert str(tmp_path) not in resp.text
    assert car.app.admin.offline is False


# --- AS5: precedence; AS19: a slow write blocks nothing ---


def exposed(settings: Settings) -> ExposureMonitor:
    """A monitor whose every address accepts: the node is exposed (REQ-19)."""

    def connected(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        return Outcome.CONNECTED, ""

    return monitor_for(settings, lambda: list(PASSING_ADDRESSES), connected)


def chat(car, rid: str, key: str) -> httpx.Response:
    """One attempt: a request that should be admitted must not lose its reply."""
    return call(car, "POST", "/api/chat", rid, key, CHAT)


def _windows_reset(exc: BaseException) -> bool:
    """The tracked Windows reset (#122): a `ConnectionResetError` or `ConnectionAbortedError`
    (WSAECONNRESET, WSAECONNABORTED) somewhere under httpx's error, on Windows only."""
    if sys.platform != "win32":
        return False
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, (ConnectionResetError, ConnectionAbortedError)):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


@pytest.mark.parametrize(
    ("platform", "os_error", "retried"),
    [
        ("win32", ConnectionResetError(10054, "reset"), True),
        ("win32", ConnectionAbortedError(10053, "aborted"), True),
        ("win32", OSError(5, "other"), False),
        ("win32", None, False),
        ("linux", ConnectionResetError(104, "reset"), False),
    ],
)
def test_only_the_tracked_windows_reset_is_retried(monkeypatch, platform, os_error, retried):
    """#250 F9: a refusal probe retries only #122's reset, on Windows; any other lost reply
    fails. httpx chains the OS error as httpx error <- httpcore error <- OSError."""
    monkeypatch.setattr(sys, "platform", platform)
    exc = httpx.ReadError("lost")
    if os_error is not None:
        inner = httpcore.ReadError(str(os_error))
        inner.__cause__ = os_error
        exc.__cause__ = inner
    assert _windows_reset(exc) is retried


def refused(send: Callable[[], httpx.Response], rid: str, retries: int = 2) -> httpx.Response:
    """For a request that should be refused: a refusal sent before the body is read can
    reach a Windows client as a reset (#122), which alone is retried, up to `retries` times,
    as #114's ruling A does, and printed; any other lost reply fails (#250 F9)."""
    for _ in range(retries):
        try:
            return send()
        except (httpx.ReadError, httpx.WriteError) as exc:
            if not _windows_reset(exc):
                raise
            print(f"chat {rid}: retried after a reset: {exc!r}")
    return send()


@pytest.mark.parametrize(("resets", "retries", "answered"), [(1, 1, True), (2, 1, False)])
def test_refused_retries_at_most_its_budget(monkeypatch, resets, retries, answered):
    """#254 F3: with one retry, one tracked Windows reset is retried and two fail."""
    monkeypatch.setattr(sys, "platform", "win32")
    calls = []

    def send() -> httpx.Response:
        calls.append(1)
        if len(calls) <= resets:
            exc = httpx.ReadError("lost")
            exc.__cause__ = ConnectionResetError(10054, "reset")
            raise exc
        return httpx.Response(503)

    if answered:
        assert refused(send, "f3", retries=retries).status_code == 503
    else:
        with pytest.raises(httpx.ReadError):
            refused(send, "f3", retries=retries)
    assert len(calls) == min(resets + 1, retries + 1)


def refused_chat(car, rid: str, key: str) -> httpx.Response:
    return refused(lambda: chat(car, rid, key), rid)


@pytest.mark.td("AS5")
def test_offline_comes_first_in_the_refusals(fake_ollama, sidecar, keys):
    """Offline beats exposure, `NODE_STARTING` (during the startup quarantine) and busy; and
    `online` during the quarantine or with a slot held shortens neither."""
    car = sidecar(fake_ollama.url, gate=ready_gate()[0], keys=keys.tables, exposure=exposed)
    assert refused_chat(car, "as5-exposed", keys.infer).json()["error_code"] == "OLLAMA_EXPOSED"
    assert call(car, "POST", OFFLINE, "as5-off-1", keys.admin).status_code == 200
    assert refused_chat(car, "as5-exposed-off", keys.infer).json()["error_code"] == "NODE_OFFLINE"

    clock = FakeClock()
    starting = Gate(1, 15, 10, 1800, clock=clock, wall=lambda: 1.7e9)
    car = sidecar(fake_ollama.url, gate=starting, keys=keys.tables)
    assert call(car, "POST", OFFLINE, "as5-off-2", keys.admin).status_code == 200
    assert refused_chat(car, "as5-starting-off", keys.infer).json()["error_code"] == "NODE_OFFLINE"
    assert call(car, "POST", ONLINE, "as5-on-2", keys.admin).status_code == 200
    assert refused_chat(car, "as5-starting", keys.infer).json()["error_code"] == "NODE_STARTING"

    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, keys=keys.tables)
    lease = gate.try_acquire("/api/chat", "as5-holder")
    assert isinstance(lease, Lease)
    assert call(car, "POST", OFFLINE, "as5-off-3", keys.admin).status_code == 200
    assert refused_chat(car, "as5-busy-off", keys.infer).json()["error_code"] == "NODE_OFFLINE"
    assert call(car, "POST", ONLINE, "as5-on-3", keys.admin).status_code == 200
    assert refused_chat(car, "as5-busy", keys.infer).json()["error_code"] == "GPU_BUSY"
    lease.finish(clean=False)  # an unclean end: the slot drains (REQ-12a)
    assert call(car, "POST", OFFLINE, "as5-off-4", keys.admin).status_code == 200
    assert refused_chat(car, "as5-drain-off", keys.infer).json()["error_code"] == "NODE_OFFLINE"
    assert call(car, "POST", ONLINE, "as5-on-4", keys.admin).status_code == 200
    assert refused_chat(car, "as5-draining", keys.infer).json()["error_code"] == "GPU_BUSY"


@pytest.mark.td("AS19")
def test_a_slow_write_blocks_neither_ungated_requests_nor_admission(
    fake_ollama, sidecar, keys, monkeypatch
):
    """The write runs in a worker thread (TD-slice-4c §2.2): while it takes 2 s, an ungated
    request and a gated one (admitted: the change is not yet published) answer within 500 ms."""
    fake_ollama.script("GET", "/api/tags", OK)
    fake_ollama.script("POST", "/api/chat", OK)
    car, gate = started(sidecar, fake_ollama, keys)
    switch = car.app.admin
    writing = threading.Event()
    real_write = switch._write

    def slow(new: state.AdminState) -> state.WriteResult:
        writing.set()
        time.sleep(2)
        return real_write(new)

    monkeypatch.setattr(switch, "_write", slow)
    results: list[httpx.Response] = []
    worker = threading.Thread(
        target=lambda: results.append(call(car, "POST", OFFLINE, "as19-off", keys.admin))
    )
    worker.start()
    assert writing.wait(WAIT_S)
    for rid, method, path, body in (
        ("as19-tags", "GET", "/api/tags", None),
        ("as19-chat", "POST", "/api/chat", CHAT),
    ):
        began = time.perf_counter()
        resp = call(car, method, path, rid, keys.infer, body)
        assert resp.status_code == 200, path
        assert time.perf_counter() - began < 0.5 + timer_slack(), path
    worker.join(WAIT_S)
    assert results and results[0].status_code == 200
    assert switch.offline is True
    wait_for(lambda: all_free(gate))  # a slot is freed just after its response is sent


# --- AS3: the barrier ---

# The write's steps on this OS (TD-slice-4c §2.1): each is paused in turn.
STEPS = (
    ("open_excl", "write", "fsync", "close", "move_file_ex")
    if sys.platform == "win32"
    else ("open_excl", "write", "fsync", "close", "replace", "fsync_dir")
)


class PausingFs(state.RealFs):
    """The real file system, paused at the step `pause_at` names until `release` is set.
    `trail` records when each step began, to show where a write that never paused stalled."""

    def __init__(self) -> None:
        self.pause_at: str | None = None
        self.paused = threading.Event()
        self.release = threading.Event()
        self.trail: list[tuple[str, float]] = []

    def _step(self, name: str) -> None:
        self.trail.append((name, time.perf_counter()))
        if name == self.pause_at:
            self.paused.set()
            assert self.release.wait(WAIT_S)

    def exists(self, path):  # type: ignore[no-untyped-def]
        self._step("exists")  # never a pause point: recorded only
        return super().exists(path)

    def open_excl(self, path, mode):  # type: ignore[no-untyped-def]
        self._step("open_excl")
        return super().open_excl(path, mode)

    def write(self, fd, data):  # type: ignore[no-untyped-def]
        self._step("write")
        super().write(fd, data)

    def fsync(self, fd):  # type: ignore[no-untyped-def]
        self._step("fsync")
        super().fsync(fd)

    def close(self, fd):  # type: ignore[no-untyped-def]
        self._step("close")
        super().close(fd)

    def replace(self, src, dst):  # type: ignore[no-untyped-def]
        self._step("replace")
        super().replace(src, dst)

    def fsync_dir(self, path):  # type: ignore[no-untyped-def]
        self._step("fsync_dir")
        super().fsync_dir(path)

    def move_file_ex(self, src, dst):  # type: ignore[no-untyped-def]
        self._step("move_file_ex")
        super().move_file_ex(src, dst)


@pytest.mark.td("AS3")
def test_no_request_is_admitted_after_the_commit_point(fake_ollama, sidecar, keys, tmp_path):
    """With each step of the write paused in turn, during an `offline` call and then an
    `online` one: a gated request sent during the pause is admitted on the state before the
    commit, and one sent after the call has answered sees the new state. The gate records
    what the switch published at every `try_acquire`: nothing is ever admitted while it is
    offline."""
    fake_ollama.script("POST", "/api/chat", OK)
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    fs = PausingFs()
    switch = AdminSwitch(directory, test_mode=True, fs=fs)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, keys=keys.tables, admin=lambda _s: switch)
    seen: list[tuple[bool, int, bool]] = []
    acquire = gate.try_acquire

    def recording(path: str, rid: str):  # type: ignore[no-untyped-def]
        published = switch.state
        result = acquire(path, rid)
        seen.append((published.offline, published.revision, isinstance(result, Lease)))
        return result

    gate.try_acquire = recording  # type: ignore[method-assign]
    write, set_offline, set_online = switch._write, switch.set_offline, switch.set_online

    def timed_write(new: state.AdminState) -> state.WriteResult:
        fs.trail.append(("_write", time.perf_counter()))  # anyio's thread entered _write
        result = write(new)
        fs.trail.append((f"_write -> {type(result).__name__}", time.perf_counter()))
        return result

    async def timed_offline(*args):  # type: ignore[no-untyped-def]
        fs.trail.append(("set_offline", time.perf_counter()))  # the route called the switch
        return await set_offline(*args)

    async def timed_online(*args):  # type: ignore[no-untyped-def]
        fs.trail.append(("set_online", time.perf_counter()))
        return await set_online(*args)

    switch._write = timed_write  # type: ignore[method-assign]
    switch.set_offline = timed_offline  # type: ignore[method-assign]
    switch.set_online = timed_online  # type: ignore[method-assign]

    def trail() -> list[tuple[str, float]]:
        return [(n, round(t - began, 3)) for n, t in list(fs.trail)]

    # Each step paused once in an `offline` call and once in the `online` call after it.
    runs = [(step, going_offline) for step in STEPS for going_offline in (True, False)]
    for i, (step, going_offline) in enumerate(runs):
        before = switch.state.revision
        fs.pause_at, fs.paused, fs.release = step, threading.Event(), threading.Event()
        fs.trail.clear()
        began = time.perf_counter()
        replies: list[httpx.Response] = []
        errors: list[httpx.HTTPError] = []  # kept for the message, not raised in the thread

        def run(
            p: str = OFFLINE if going_offline else ONLINE,
            n: int = i,
            r: list[httpx.Response] = replies,
            e: list[httpx.HTTPError] = errors,
        ) -> None:
            try:
                r.append(call(car, "POST", p, f"as3-{n}", keys.admin))
            except httpx.HTTPError as exc:
                e.append(exc)

        worker = threading.Thread(target=run)
        worker.start()
        if not fs.paused.wait(WAIT_S):
            # Where the call stalled (Windows run 49191853444): wait again on the file system's
            # side, not the client's (#254 F5), so a late pause shows apart from a hung step.
            first = trail()
            late = fs.paused.wait(WAIT_S)
            second = trail()
            fs.release.set()
            worker.join(WAIT_S)
            pytest.fail(
                f"{step}: no pause in {WAIT_S}s: {first}; paused {late} {WAIT_S}s later: "
                f"{second}; client: {errors}"
            )
        want_during = "NODE_OFFLINE" if not going_offline else None
        probe = chat if want_during is None else refused_chat
        during = probe(car, f"as3-during-{i}", keys.infer)
        if want_during is None:
            assert during.status_code == 200, step
            # admitted on the state before the commit: its revision, never the new one
            assert seen[-1] == (False, before, True), step
        else:
            assert during.json()["error_code"] == want_during, step
        fs.release.set()
        worker.join(WAIT_S)
        assert replies and replies[0].status_code == 200, (step, trail(), errors)
        assert switch.state.revision == before + 1
        after = (refused_chat if going_offline else chat)(car, f"as3-after-{i}", keys.infer)
        if going_offline:
            assert after.json()["error_code"] == "NODE_OFFLINE", step
        else:
            assert after.status_code == 200, step
    assert seen, "no request reached admission"
    assert not any(offline for offline, _, _ in seen)  # none reached admission while offline
    assert all(admitted for _, _, admitted in seen)
    wait_for(lambda: all_free(gate))  # a slot is freed just after its response is sent


# --- AS11: the startup half ---


@pytest.mark.td("AS11")
@pytest.mark.td("AS13")
def test_the_lifespan_reads_the_state_before_serving(fake_ollama, tmp_path, contract_schemas):
    """The app builds its own switch from `SERIATIM_NODE_STATE_DIR` (test mode) and reads it
    before the listener opens: a missing file starts the node offline, `state file missing`,
    so a gated request gets `NODE_OFFLINE`; after `init-state` the next start is online."""
    fake_ollama.script("POST", "/api/chat", OK)
    directory = tmp_path / "state"
    settings = make_settings(fake_ollama.url, state_dir=directory)
    app = create_app(settings, gate=ready_gate()[0], exposure=passing_monitor(settings))
    server = ThreadServer(app, reserve_socket(), lifespan="on").start()
    try:
        url = f"http://{LOOPBACK}:{server.port}"
        resp = refused(  # one tracked retry (#254 F3)
            lambda: httpx.post(url + "/api/chat", content=CHAT, timeout=WAIT_S), "as11", retries=1
        )
        assert resp.json()["error_code"] == "NODE_OFFLINE"
        status_doc = httpx.get(url + "/seriatim/status", timeout=WAIT_S).json()
        contract_schemas["NodeStatus"].validate(status_doc)  # with `date-time` checked
        admin_state = status_doc["admin_state"]
        assert (admin_state["offline"], admin_state["reason"]) == (True, "state file missing")
        assert admin_state["revision"] == 0
    finally:
        server.stop()
    assert state.init_state(directory, test_mode=True).outcome == "created"
    app = create_app(settings, gate=ready_gate()[0], exposure=passing_monitor(settings))
    server = ThreadServer(app, reserve_socket(), lifespan="on").start()
    try:
        url = f"http://{LOOPBACK}:{server.port}"
        assert httpx.post(url + "/api/chat", content=CHAT, timeout=WAIT_S).status_code == 200
    finally:
        server.stop()


_GOOD_FILE = {
    "format": 1,
    "offline": False,
    "reason": None,
    "since": "2026-12-11T06:45:00Z",
    "changed_by": None,
    "epoch": "a" * 32,
    "revision": 4,
}


@pytest.mark.td("AS10")
@pytest.mark.td("AS11")
@pytest.mark.parametrize(
    ("what", "reason"),
    [
        ("missing-file", "state file missing"),
        ("bad-json", "state file unreadable"),
        ("since-not-a-time", "state file unreadable"),
        ("good", None),
    ],
)
def test_the_lifespan_starts_from_what_the_file_holds(
    fake_ollama, tmp_path, contract_schemas, what, reason
):
    """AS10 and AS11's startup half through the app: an unreadable file (bad JSON, or a
    `since` the contract's `date-time` refuses, #237 F3) or a missing one starts the node
    offline in a new epoch at revision 0, and status's `admin_state` meets the contract; a
    good file is served as it is."""
    fake_ollama.script("POST", "/api/chat", OK)
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    if sys.platform != "win32":
        directory.chmod(0o700)
    doc = dict(_GOOD_FILE)
    if what == "since-not-a-time":
        doc["since"] = "yesterday"
    if what == "bad-json":
        (directory / state.FILE_NAME).write_bytes(b"{not json")
    elif what != "missing-file":
        (directory / state.FILE_NAME).write_text(json.dumps(doc))
    settings = make_settings(fake_ollama.url, state_dir=directory)
    app = create_app(settings, gate=ready_gate()[0], exposure=passing_monitor(settings))
    server = ThreadServer(app, reserve_socket(), lifespan="on").start()
    try:
        url = f"http://{LOOPBACK}:{server.port}"
        chat = httpx.post(url + "/api/chat", content=CHAT, timeout=WAIT_S)
        status_doc = httpx.get(url + "/seriatim/status", timeout=WAIT_S).json()
    finally:
        server.stop()
    contract_schemas["NodeStatus"].validate(status_doc)  # with `date-time` checked
    admin_state = status_doc["admin_state"]
    if reason is None:
        assert chat.status_code == 200
        light = {"light": "green", "light_reason": None, "cleared_at": None}
        assert admin_state == {k: v for k, v in _GOOD_FILE.items() if k != "format"} | light
        return
    assert chat.json()["error_code"] == "NODE_OFFLINE"
    assert (admin_state["offline"], admin_state["reason"]) == (True, reason)
    assert admin_state["revision"] == 0 and admin_state["epoch"] != _GOOD_FILE["epoch"]


# --- AS33: a cancelled switch request still gets its access line (#237 F2) ---


@pytest.mark.td("AS33")
def test_a_cancelled_switch_request_logs_one_line(tmp_path, capsys):
    """The switch finishes its write and publish before a cancellation is raised again, so a
    request cancelled mid-write may have committed: it still writes one access line, with its
    method, request id and the bytes it received."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    fs = PausingFs()
    fs.pause_at = "fsync"
    switch = AdminSwitch(directory, test_mode=True, fs=fs)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    app = create_app(
        settings, gate=ready_gate()[0], exposure=passing_monitor(settings), admin=switch
    )
    body = b'{"reason":"maintenance"}'
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": OFFLINE,
        "raw_path": OFFLINE.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"x"),
            (b"content-length", str(len(body)).encode()),
            (b"x-request-id", b"as33-cancel"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[dict] = []

    async def receive():
        if frames:
            return frames.pop()
        await anyio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def main():
        # A server shutting down cancels the request's task with `Task.cancel()` (§2.2).
        task = asyncio.ensure_future(app(scope, receive, send))
        await anyio.to_thread.run_sync(fs.paused.wait, WAIT_S)
        task.cancel()
        fs.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    capsys.readouterr()
    asyncio.run(main())
    assert sent == []  # cancelled before any answer
    assert switch.state.offline and switch.state.revision == 1
    assert state.load(directory, test_mode=True) == switch.state  # committed and persisted
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-cancel"]
    assert len(lines) == 1
    (line,) = lines
    assert (line["method"], line["outcome"], line["status"], line["level"]) == (
        "POST",
        "cancelled",
        None,
        "INFO",
    )
    assert (line["bytes_in"], line["bytes_out"]) == (len(body), 0)


@pytest.mark.td("AS33")
def test_a_switch_client_gone_during_its_body_logs_one_line(tmp_path, capsys):
    """#237 F19: a client that disconnects while its body arrives gets no answer and no
    change; the request writes one `client_disconnect` line at `INFO`, `status: null`, with
    the bytes read so far."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    switch = AdminSwitch(directory, test_mode=True)
    switch.start()
    before = switch.state
    settings = make_settings("http://127.0.0.1:9")
    app = create_app(
        settings, gate=ready_gate()[0], exposure=passing_monitor(settings), admin=switch
    )
    part = b'{"reason":'
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": OFFLINE,
        "raw_path": OFFLINE.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"x"),
            (b"content-length", b"24"),
            (b"x-request-id", b"as33-gone"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [
        {"type": "http.disconnect"},
        {"type": "http.request", "body": part, "more_body": True},
    ]
    sent: list[dict] = []

    async def receive():
        return frames.pop()

    async def send(message):
        sent.append(message)

    capsys.readouterr()
    asyncio.run(app(scope, receive, send))
    assert sent == []  # no answer can reach it
    assert switch.state == before  # nothing changed
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-gone"]
    assert len(lines) == 1
    (line,) = lines
    assert (line["method"], line["outcome"], line["status"], line["level"]) == (
        "POST",
        "client_disconnect",
        None,
        "INFO",
    )
    assert (line["bytes_in"], line["bytes_out"]) == (len(part), 0)


@pytest.mark.td("AS33")
def test_a_switch_request_cancelled_while_its_body_arrives_logs_one_line(tmp_path, capsys):
    """A shutdown while the body is still arriving: nothing is committed, and the request
    still writes its one line, with the bytes received so far."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    switch = AdminSwitch(directory, test_mode=True)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    app = create_app(
        settings, gate=ready_gate()[0], exposure=passing_monitor(settings), admin=switch
    )
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": OFFLINE,
        "raw_path": OFFLINE.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"x"),
            (b"content-length", b"40"),
            (b"x-request-id", b"as33-cancel-body"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": b'{"reason":', "more_body": True}]
    waiting = asyncio.Event()
    sent: list[dict] = []

    async def receive():
        if frames:
            return frames.pop()
        waiting.set()
        await asyncio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def main():
        task = asyncio.ensure_future(app(scope, receive, send))
        await asyncio.wait_for(waiting.wait(), WAIT_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    capsys.readouterr()
    asyncio.run(main())
    assert sent == []
    assert not switch.offline and switch.state.revision == 0
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-cancel-body"]
    assert len(lines) == 1
    (line,) = lines
    assert (line["method"], line["outcome"], line["status"]) == ("POST", "cancelled", None)
    assert (line["bytes_in"], line["bytes_out"]) == (10, 0)


@pytest.mark.td("AS33")
@pytest.mark.parametrize(
    ("body", "outcome", "status", "committed"),
    [
        pytest.param(b'{"reason":"maintenance"}', "ok", 200, True, id="the-200"),
        pytest.param(b'{"reason":', "rejected", 400, False, id="an-error-reply"),
    ],
)
@pytest.mark.parametrize("log_fails", [False, True], ids=["logged", "log-write-fails"])
def test_a_switch_request_cancelled_while_its_answer_is_sent_notes_the_failed_write(
    tmp_path, capsys, monkeypatch, body, outcome, status, committed, log_fails
):
    """A shutdown while the answer is being sent (#237 F7): the cancellation still propagates,
    and the request's one line carries `client_write_failed` (L2, ruled on #60), for the 200
    and for an error reply through `reply` alike. Nothing was sent, so `bytes_out` is 0. A
    line that can't be written (a closed stdout) is dropped and the task still ends
    cancelled, not with the write's error (#301 F3)."""
    tried: list[object] = []
    if log_fails:
        real_emit = RequestLog.emit

        def emit(self, *, level="INFO", **fields):  # type: ignore[no-untyped-def]
            if fields.get("request_id") == "as33-cancel-send":
                tried.append(fields["outcome"])
                raise BrokenPipeError("stdout closed")
            real_emit(self, level=level, **fields)

        monkeypatch.setattr(RequestLog, "emit", emit)
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    switch = AdminSwitch(directory, test_mode=True)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    app = create_app(
        settings, gate=ready_gate()[0], exposure=passing_monitor(settings), admin=switch
    )
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": OFFLINE,
        "raw_path": OFFLINE.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"x"),
            (b"content-length", str(len(body)).encode()),
            (b"x-request-id", b"as33-cancel-send"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": body, "more_body": False}]
    sending = asyncio.Event()
    started: list[int] = []

    async def receive():
        if frames:
            return frames.pop()
        await asyncio.sleep(30)
        return {"type": "http.disconnect"}

    async def send(message):
        started.append(message["status"])
        sending.set()
        await asyncio.sleep(30)  # the client never takes the response start

    async def main():
        task = asyncio.ensure_future(app(scope, receive, send))
        await asyncio.wait_for(sending.wait(), WAIT_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    capsys.readouterr()
    asyncio.run(main())
    assert started == [status]
    assert switch.offline is committed
    assert switch.state.revision == (1 if committed else 0)
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-cancel-send"]
    if log_fails:
        assert (tried, lines) == ([outcome], [])
        return
    assert len(lines) == 1
    (line,) = lines
    assert (line["method"], line["outcome"], line["status"]) == ("POST", outcome, status)
    assert (line["client_write_failed"], line["client_write_failed_reason"]) == (
        True,
        "CancelledError",
    )
    assert (line["bytes_in"], line["bytes_out"]) == (len(body), 0)


@pytest.mark.td("AS33")
@pytest.mark.parametrize(
    ("yields", "frames_sent", "write_failed"),
    [
        pytest.param(False, ["http.response.start", "http.response.body"], None, id="no-yield"),
        pytest.param(True, [], True, id="send-yields-first"),
    ],
)
def test_a_cancel_scope_during_the_write_reaches_the_answer_only_at_a_checkpoint(
    tmp_path, capsys, yields, frames_sent, write_failed
):
    """#237 F13: a cancel scope cancelled while the switch's fsync is paused. The shield
    holds it until the commit; it then lands at the task's next real checkpoint. A `send`
    that never yields (uvicorn's, with an unpaused transport) sends the whole 200 and the
    line is a plain `ok`; one that yields first is cancelled there, sends nothing, and the
    line is `ok`/200 with `client_write_failed`. The change is committed either way."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    fs = PausingFs()
    fs.pause_at = "fsync"
    switch = AdminSwitch(directory, test_mode=True, fs=fs)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    app = create_app(
        settings, gate=ready_gate()[0], exposure=passing_monitor(settings), admin=switch
    )
    body = b'{"reason":"maintenance"}'
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": OFFLINE,
        "raw_path": OFFLINE.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"x"),
            (b"content-length", str(len(body)).encode()),
            (b"x-request-id", b"as33-scope"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    frames = [{"type": "http.request", "body": body, "more_body": False}]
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
        async with anyio.create_task_group() as tg:
            tg.start_soon(app, scope, receive, send)
            assert await anyio.to_thread.run_sync(fs.paused.wait, WAIT_S)
            tg.cancel_scope.cancel()
            fs.release.set()

    capsys.readouterr()
    anyio.run(main)
    assert sent == frames_sent
    assert switch.offline and switch.persisted and state.load(directory, test_mode=True).offline
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-scope"]
    assert len(lines) == 1
    (line,) = lines
    assert (line["method"], line["outcome"], line["status"]) == ("POST", "ok", 200)
    assert line.get("client_write_failed") is write_failed


@pytest.mark.td("AS33")
def test_a_gated_request_cancelled_while_its_offline_503_is_sent_notes_the_failed_write(
    tmp_path, capsys
):
    """The proxy's refusal before a slot (`_refuse`) sends the switch's `NODE_OFFLINE` 503: a
    shutdown while it is being sent keeps `outcome: offline` and marks `client_write_failed`
    on the request's one line (L2; #237 F7), and the cancellation still propagates."""
    directory = tmp_path / "state"
    assert state.init_state(directory, test_mode=True).outcome == "created"
    switch = AdminSwitch(directory, test_mode=True)
    switch.start()
    settings = make_settings("http://127.0.0.1:9")
    app = create_app(
        settings, gate=ready_gate()[0], exposure=passing_monitor(settings), admin=switch
    )
    body = b'{"model":"m","messages":[]}'
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/chat",
        "raw_path": b"/api/chat",
        "query_string": b"",
        "headers": [
            (b"host", b"x"),
            (b"content-length", str(len(body)).encode()),
            (b"x-request-id", b"as33-cancel-503"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    sending = asyncio.Event()
    started: list[int] = []

    async def receive():
        await asyncio.sleep(30)  # never read: offline refuses before the body
        return {"type": "http.disconnect"}

    async def send(message):
        started.append(message["status"])
        sending.set()
        await asyncio.sleep(30)  # the client never takes the response start

    async def main():
        stopping = asyncio.Event()
        ready = asyncio.Event()
        startup = [{"type": "lifespan.startup"}]

        async def life_receive():
            if startup:
                return startup.pop()
            await stopping.wait()
            return {"type": "lifespan.shutdown"}

        async def life_send(message):
            if message["type"] == "lifespan.startup.complete":
                ready.set()

        life = asyncio.ensure_future(
            app(
                {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}},
                life_receive,
                life_send,
            )
        )
        await asyncio.wait_for(ready.wait(), WAIT_S)
        assert (await switch.set_offline("maintenance", None)).error is None
        task = asyncio.ensure_future(app(scope, receive, send))
        await asyncio.wait_for(sending.wait(), WAIT_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        stopping.set()
        await asyncio.wait_for(life, WAIT_S)

    capsys.readouterr()
    asyncio.run(main())
    assert started == [503]
    lines = [d for d in log_lines(capsys.readouterr().out) if d["request_id"] == "as33-cancel-503"]
    assert len(lines) == 1
    (line,) = lines
    assert (line["outcome"], line["status"], line["bytes_out"]) == ("offline", 503, 0)
    assert (line["client_write_failed"], line["client_write_failed_reason"]) == (
        True,
        "CancelledError",
    )
