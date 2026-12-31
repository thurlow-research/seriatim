"""The real-socket test harness (TD-slice-1 §7). `conftest.py` exposes it as fixtures.

- `FakeOllama`: a real uvicorn server on 127.0.0.1 running a small ASGI app that each test
  scripts per route. Every request is recorded with its raw method, path, query, headers and
  body.
- `RawUpstream`: a plain socket server for the faults an ASGI app can't produce.
- `start_sidecar`: runs `create_app(settings)` under a real uvicorn server (h11) on
  127.0.0.1, with `ollama_url` pointing at the fake (or at a port nothing listens on), and a
  passing exposure monitor and a capacity sampler replaying `none.json`'s case unless the test
  gives its own (TD-slice-4a and TD-slice-4b Appendix B).
- `start_process`: runs `python -m seriatim_node` as a subprocess (`test_process.py`), with an
  exposure fixture whose addresses all refuse unless the test names another (Q14), and a
  probe fixture of `none.json`'s case (TD-slice-4b CP3), so no test runs a real probe.
- `ContractBodies` and `check_contract_bodies`: every error body, in-stream record and health
  body the sidecar makes in a test, checked against the contract (K-OAS2; `conftest.py`), and
  every status document where a test module collects them (`collect_status_bodies`).

Servers run in their own thread and event loop, so tests stay synchronous and work the same
on Linux, macOS and Windows. Every in-process server's socket is bound by the harness to an
ephemeral port before the server starts, so a test always knows the port, and a port can be
held closed ("Ollama is down") and started later on the same socket. A subprocess sidecar
binds its own listen port, which the harness picks with `closed_port()`.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import functools
import hashlib
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from typing import IO, Any

import httpx
import jsonschema
import uvicorn
import yaml

from seriatim_node import apple, nvidia, state
from seriatim_node.admin import AdminSwitch
from seriatim_node.app import RequestLog, _Dispatcher, create_app
from seriatim_node.capacity import (
    CapacitySampler,
    Context,
    ReplayHost,
    measurement,
    parse_recording,
)
from seriatim_node.config import Settings, load_settings
from seriatim_node.exposure import (
    Address,
    ExposureMonitor,
    Outcome,
    Probe,
    check_bound_s,
    run_check,
)
from seriatim_node.gate import Gate, SlotState

LOOPBACK = "127.0.0.1"
# Not a Seriatim route: the sidecar answers it itself, 404 in test mode and 401 with keys
# (an unknown `/seriatim/*` path needs `admin`, TD-slice-2 §2.3), never through Ollama.
READY_PATH = "/seriatim/ready"
# TD §7 "Timing": an elapsed-time assertion may overrun its target by this much.
TIMING_BOUND_S = 0.5 if os.environ.get("CI") == "true" else 0.1
# The asyncio loop's clock is time.monotonic(); its tick is TICK_S (about 15.6 ms on Windows up
# to Python 3.12, and tiny on Linux, macOS and Windows 3.13+). See `timer_slack` (#97).
TICK_S = time.get_clock_info("monotonic").resolution
STALL_LIMIT_S = 30.0  # a stalled fake gives up after this, so teardown can never hang
WAIT_S = 5.0  # TD §7: tests wait on events for at most this long, so a hang fails the test
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "ollama-0.40.22.json"
PROBES = Path(__file__).resolve().parents[1] / "fixtures" / "probes"
# Resolved from this file, so the same path works when mutmut copies tests/ and contract/ into
# node/ (tools/ci/mutation.py).
CONTRACT_PATH = Path(__file__).resolve().parents[2] / "contract" / "openapi.yaml"


def timer_slack(n: int = 1) -> float:
    """How much earlier than its delay, by perf_counter, a chain of `n` event-loop timers can
    end: (n + 1) ticks. Each timer's deadline is loop.time() + delay, and loop.time() lags real
    time by up to a tick, so the chain's first deadline is up to one tick early. Then the loop
    runs any timer due within one tick of loop.time(), so each timer can fire one tick early
    again. Each bound is strict, so no extra margin is added for delays that aren't a whole
    number of ticks."""
    return (n + 1) * TICK_S


def refused_post(url: str, **kw: Any) -> httpx.Response:
    """A `POST` the sidecar will refuse before admission (429 or 503), sent with no body.

    A refusal sent before a declared body is read carries `Connection: close` (S1-8), and the
    body is never read (B3). httpx writes the body after the headers, so its bytes can reach
    the socket after uvicorn's last read; uvicorn then closes with them unread, and the OS
    answers that close with a reset. Windows drops the received but unread response when the
    reset arrives (`WinError 10053` on the next read), where Linux still delivers it first.
    A test that needs only the refusal sends no body; the close itself is tested with raw
    sockets, which write the whole request at once."""
    return httpx.post(url, content=b"", timeout=WAIT_S, **kw)


def wait_for(predicate: Callable[[], object], timeout: float = WAIT_S) -> None:
    """Poll until `predicate()` is true; fail (never pass) on a timeout."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for a condition")
        time.sleep(0.002)


# Every port `closed_port` has handed out in this process. The OS may hand a just-freed port
# to the next bind of port 0, so a server reserved after a `closed_port()` could land on the
# "dead" upstream's port and answer for it (#160). `reserve_socket` and `closed_port` never
# take one of these.
_HANDED_OUT: set[int] = set()
# Other processes running this harness (mutmut's workers) share the port namespace but not the
# set (#461). So a handed-out port is also claimed with a UDP socket on the same number, held
# until the process exits: every process sees it, and a TCP connect is still refused.
_CLAIMS: list[socket.socket] = []
_HANDED_OUT_LOCK = threading.Lock()
# How many ephemeral ports one call may skip before it gives up. It is large because Windows
# reserves UDP ports in blocks of 100, often side by side, where TCP is not reserved: no claim
# can be made in them, and port 0 binds walk through them one port at a time.
_PORT_TRIES = 1024
# The errno of each refused claim, so that giving up says why.
_REFUSED: Counter[int | None] = Counter()


def _claim(port: int) -> socket.socket | None:
    """The claim on `port`, or None when someone holds it already."""
    claim = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        claim.bind((LOOPBACK, port))
    except OSError as err:
        claim.close()
        _REFUSED[err.errno] += 1
        return None
    except BaseException:
        claim.close()
        raise
    return claim


def _bind_fresh() -> tuple[socket.socket, socket.socket]:
    """A TCP socket bound to an ephemeral loopback port that no `closed_port` call, in this
    process or another, has handed out, and the claim on that port.
    The caller holds `_HANDED_OUT_LOCK`. A skipped socket is closed at once, not held: held
    bound but not listening, a dead upstream's port would drop a SYN on macOS instead of
    refusing it, for as long as the search took. A bind that fails closes its socket before
    the error propagates, so no socket is left to the garbage collector."""
    for _ in range(_PORT_TRIES):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((LOOPBACK, 0))
            port = sock.getsockname()[1]
            claim = None if port in _HANDED_OUT else _claim(port)
        except BaseException:
            sock.close()
            raise
        if claim is not None:
            return sock, claim
        sock.close()
    raise RuntimeError(
        f"no fresh loopback port in {_PORT_TRIES} tries; refused claims by errno: {dict(_REFUSED)}"
    )


def reserve_socket() -> socket.socket:
    """A TCP socket bound to an ephemeral loopback port, not yet listening, so a server can be
    started on it later. Until then nothing answers: Linux and Windows refuse a connection,
    but macOS drops the SYN, so a connection hangs until its connect timeout. A test that
    needs the refusal itself uses `closed_port`. The port is never one `closed_port` handed
    out (#160)."""
    with _HANDED_OUT_LOCK:
        sock, claim = _bind_fresh()
        claim.close()  # the bound socket holds the port from here
        return sock


def closed_port() -> int:
    """An ephemeral loopback port with no socket bound to it, so every OS refuses a connection
    at once. The port was free a moment ago. No later call returns it again, and
    `reserve_socket` (which in-process servers bind through) never takes it, so neither a
    subprocess sidecar, whose listen port comes from this function, nor an in-process server
    lands on a dead upstream's port (#160)."""
    with _HANDED_OUT_LOCK:
        sock, claim = _bind_fresh()
        _CLAIMS.append(claim)  # taken before the TCP socket lets the port go
        with sock:
            port: int = sock.getsockname()[1]
        _HANDED_OUT.add(port)
        return port


# How long `ThreadServer.start` waits for uvicorn's startup. The lifespan runs a first exposure
# check before uvicorn reports it started (TD-slice-4a Q2); a test that builds the app without
# a monitor or a fixture (A12, A13) runs the real one, whose time depends on the host's
# interfaces, up to `check_bound_s` at the default probe timeout (16 s). So the wait is that
# bound plus the 10 s every other startup has, and never depends on the host.
START_S = 10 + check_bound_s(Settings.model_fields["exposure_probe_timeout_s"].default)

# How long the fake Ollama keeps an idle keep-alive connection open (`FakeOllama.start`).
FAKE_KEEP_ALIVE_S = 300


class ThreadServer:
    """Runs an ASGI app under uvicorn (h11) on a given socket, in a background thread.
    `keep_alive_s` is how long uvicorn keeps an idle keep-alive connection open (its own
    default, 5 s, unless given)."""

    def __init__(
        self, app: Any, sock: socket.socket, *, lifespan: str, keep_alive_s: int = 5
    ) -> None:
        self.sock = sock
        self.port: int = sock.getsockname()[1]
        self.loop: asyncio.AbstractEventLoop | None = None  # the server's, from its first call

        # uvicorn inspects the app's signature to tell an app from a factory. Under mutmut the
        # app's methods take (*args, **kwargs), so it is always handed a plain 3-argument one.
        async def asgi(scope, receive, send):
            self.loop = asyncio.get_running_loop()
            await app(scope, receive, send)

        config = uvicorn.Config(
            asgi,
            http="h11",
            ws="none",
            lifespan=lifespan,
            log_config=None,
            access_log=False,
            server_header=False,
            date_header=True,
            timeout_graceful_shutdown=2,
            timeout_keep_alive=keep_alive_s,
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [sock]}, daemon=True
        )

    def start(self) -> ThreadServer:
        self.thread.start()
        deadline = time.monotonic() + START_S
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the test server did not start")
            time.sleep(0.005)
        return self

    def call(self, fn: Callable[[], Awaitable[object]]) -> object:
        """Run `fn()` on the server's own event loop and wait for it: the app's objects, such
        as its exposure monitor, belong to that one loop."""
        assert self.loop is not None, "the server has not started"
        return asyncio.run_coroutine_threadsafe(fn(), self.loop).result(WAIT_S)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)
        self.sock.close()


# --- the contract's body schemas (K-OAS2; TD §7 "Error bodies") ----------------------------


@dataclass
class ContractBodies:
    """The bodies the sidecar made during one test, as `conftest.py`'s hook collects them:
    `ErrorFactory.response` bodies, `stream_error_record` records and health bodies."""

    errors: list[bytes] = field(default_factory=list)
    records: list[bytes] = field(default_factory=list)
    health: list[bytes] = field(default_factory=list)
    status: list[bytes] = field(default_factory=list)


def contract_validators() -> dict[str, jsonschema.Draft202012Validator]:
    """Validators for `ErrorEnvelope`, `StreamErrorRecord`, `Health`, `AdminState` (the
    switch's 200, TD-slice-4c), `NodeStatus` and `OnlineResult` (`online`'s 200, §2.5),
    whose local `$ref`s resolve within the contract. `NodeStatus` and `OnlineResult` check
    formats too (`date-time`), as ST4 does."""
    contract = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    components = contract["components"]
    validators = {
        name: jsonschema.Draft202012Validator(
            {**components["schemas"][name], "components": components}
        )
        for name in ("ErrorEnvelope", "StreamErrorRecord", "Health", "AdminState")
    }
    for name in ("NodeStatus", "OnlineResult"):
        validators[name] = jsonschema.Draft202012Validator(
            {**components["schemas"][name], "components": components},
            format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
        )
    return validators


def record_doc(record: bytes) -> object:
    """The JSON one in-stream record carries: an NDJSON line, or one SSE `data:` event."""
    if record.startswith(b"data: "):
        assert record.endswith(b"\n\n") and record.count(b"\n") == 2, record
        return json.loads(record[len(b"data: ") : -2])
    assert record.endswith(b"\n") and record.count(b"\n") == 1, record
    return json.loads(record)


def check_contract_bodies(
    bodies: ContractBodies, validators: dict[str, jsonschema.Draft202012Validator]
) -> None:
    """Raise `jsonschema.ValidationError` (or `AssertionError` for a malformed record) on the
    first body that does not match its schema."""
    for body in bodies.errors:
        validators["ErrorEnvelope"].validate(json.loads(body))
    for record in bodies.records:
        validators["StreamErrorRecord"].validate(record_doc(record))
    for body in bodies.health:
        validators["Health"].validate(json.loads(body))
    for body in bodies.status:
        validators["NodeStatus"].validate(json.loads(body))


def collect_status_bodies(monkeypatch: Any, bodies: ContractBodies) -> None:
    """Add every status document the sidecar serves in this test to `bodies`, so the
    `contract_bodies` fixture validates it against `NodeStatus` at teardown (TD-slice-4a ST5)."""
    handler = _Dispatcher._status

    async def collect(self, request):
        result = await handler(self, request)
        bodies.status.append(result.body)
        return result

    monkeypatch.setattr(_Dispatcher, "_status", collect)


# --- fake_ollama ---------------------------------------------------------------------------

# A behaviour answers one request: (send, fake, receive). `receive` returns `http.disconnect`
# once the sidecar closes the connection, which is how a behaviour observes a disconnect.
Behaviour = Callable[..., Awaitable[None]]


@dataclass
class Recorded:
    method: str
    raw_path: bytes
    query: bytes
    headers: list[tuple[bytes, bytes]]
    body: bytes
    # `sink` mode (TD §7, for H10): the body is hashed as it arrives, never stored. `length`
    # grows while the body streams in; `sha256` is set once it has ended, and `complete` turns
    # false if the sidecar closed the connection first.
    length: int = 0
    sha256: str | None = None
    complete: bool = True


async def _stall(fake: FakeOllama) -> None:
    deadline = time.monotonic() + STALL_LIMIT_S
    while not fake.release.is_set() and time.monotonic() < deadline:
        # Teardown or the stall limit ends it. 50 ms is above Windows' tick (see Hold, #181).
        await asyncio.sleep(0.05)


def status(code: int, body: bytes = b"", headers: list[tuple[bytes, bytes]] = ()) -> Behaviour:
    """Answer with this status, body and headers."""

    async def run(send, fake, receive=None):
        await send(
            {
                "type": "http.response.start",
                "status": code,
                "headers": [(b"content-length", str(len(body)).encode()), *headers],
            }
        )
        await send({"type": "http.response.body", "body": body})

    return run


def stall_headers() -> Behaviour:
    """Accept the request, then send nothing until the test releases the fake."""

    async def run(send, fake, receive=None):
        await _stall(fake)

    return run


def stall_body(first: bytes, length: int) -> Behaviour:
    """Send a 200 with `Content-Length: length` and the first bytes, then stall."""

    async def run(send, fake, receive=None):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(length).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": first, "more_body": True})
        await _stall(fake)

    return run


def drip_body(length: int, every_s: float) -> Behaviour:
    """Send a 200 with `Content-Length: length`, then one byte every `every_s` seconds."""

    async def run(send, fake, receive=None):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-length", str(length).encode())],
            }
        )
        for _ in range(length - 1):
            if fake.release.is_set():
                return
            await send({"type": "http.response.body", "body": b" ", "more_body": True})
            await asyncio.sleep(every_s)
        await send({"type": "http.response.body", "body": b" "})

    return run


def exchange(exchange_id: str) -> dict:
    """One captured exchange from the S0b fixture file."""
    doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
    (found,) = [e for e in doc["exchanges"] if e["id"] == exchange_id]
    return found


def exchange_body(exchange_id: str) -> bytes:
    return base64.b64decode(exchange(exchange_id)["response"]["body_b64"])


def replay(exchange_id: str) -> Behaviour:
    """Answer as Ollama did in the capture: its status, headers and body, sent with the
    recorded chunk boundaries. Transfer-Encoding is left to uvicorn, which chunks a response
    without a Content-Length."""
    resp = exchange(exchange_id)["response"]
    body = exchange_body(exchange_id)
    headers = [
        (k.lower().encode(), v.encode())
        for k, v in resp["headers"]
        if k.lower() != "transfer-encoding"
    ]

    async def run(send, fake, receive=None):
        await send({"type": "http.response.start", "status": resp["status"], "headers": headers})
        at = 0
        for n in resp["chunks"]:
            await send({"type": "http.response.body", "body": body[at : at + n], "more_body": True})
            at += n
        await send({"type": "http.response.body", "body": b""})

    return run


def sequence(*behaviours: Behaviour) -> Behaviour:
    """The first request gets the first behaviour, the second the next, and so on; the last
    one repeats."""
    calls = [0]

    async def run(send, fake, receive=None):
        i = min(calls[0], len(behaviours) - 1)
        calls[0] += 1
        await behaviours[i](send, fake, receive)

    return run


def abort_body(first: bytes, length: int) -> Behaviour:
    """Send a 200 with `Content-Length: length` and the first bytes, then return without
    finishing: uvicorn closes the connection, so the response is cut short (an upstream reset
    as the sidecar sees it)."""

    async def run(send, fake, receive=None):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-length", str(length).encode())],
            }
        )
        await send({"type": "http.response.body", "body": first, "more_body": True})

    return run


class Hold:
    """A behaviour that holds each request until the test releases it, and records when the
    sidecar closes the connection (TD §7 `hold` and `observe_disconnect`).

    The response's headers and first chunk, if given, are sent before the hold; after a
    release, `rest` follows and the response ends. Requests are numbered in arrival order.
    """

    def __init__(
        self,
        *,
        headers: list[tuple[bytes, bytes]] | None = None,
        first: bytes | None = None,
        rest: bytes = b"",
        status_code: int = 200,
    ) -> None:
        self.headers = headers
        self.first = first
        self.rest = rest
        self.status_code = status_code
        self._go: list[threading.Event] = []
        # Each held request's wake-up, on the fake's loop: a release wakes it at once, so a
        # held request needn't poll. #181: asyncio treats a timer due within the clock's
        # resolution as ready, and Windows' monotonic clock ticks every 15.6 ms, so the old
        # 2 ms poll never blocked there: 16 held requests spun the fake's loop, holding the
        # GIL, and the likely cause of the sidecar's loop slowing by seconds in CI.
        self._wake: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self.disconnected_at: dict[int, float] = {}
        self.finished: set[int] = set()

    @property
    def entered(self) -> int:
        return len(self._go)

    def _wake_up(self, i: int) -> None:
        if i < len(self._wake):
            loop, event = self._wake[i]
            with contextlib.suppress(RuntimeError):  # the fake's loop has already closed
                loop.call_soon_threadsafe(event.set)

    def release(self, i: int = 0) -> None:
        self._go[i].set()
        self._wake_up(i)

    def release_all(self) -> None:
        for i, go in enumerate(self._go):
            go.set()
            self._wake_up(i)

    def wait_entered(self, n: int = 1) -> None:
        wait_for(lambda: self.entered >= n)

    def wait_disconnected(self, i: int = 0) -> float:
        wait_for(lambda: i in self.disconnected_at)
        return self.disconnected_at[i]

    async def __call__(self, send, fake, receive=None) -> None:
        i = len(self._go)
        go = threading.Event()
        woken = asyncio.Event()
        self._wake.append((asyncio.get_running_loop(), woken))
        self._go.append(go)
        started = self.headers is not None
        if started:
            start = {"type": "http.response.start", "status": self.status_code}
            await send({**start, "headers": self.headers})
            if self.first is not None:
                await send({"type": "http.response.body", "body": self.first, "more_body": True})
        assert receive is not None
        gone = asyncio.ensure_future(receive())  # resolves when the sidecar disconnects
        released = asyncio.ensure_future(woken.wait())
        deadline = time.monotonic() + STALL_LIMIT_S
        try:
            while not go.is_set() and not fake.release.is_set():
                if gone.done():
                    self.disconnected_at[i] = time.monotonic()
                    return
                if time.monotonic() > deadline:
                    return
                # Wakes at once on a disconnect or a release; `fake.release` (teardown) and
                # the stall limit are seen within 50 ms.
                await asyncio.wait({gone, released}, timeout=0.05, return_when="FIRST_COMPLETED")
        finally:
            for pending in (gone, released):
                if not pending.done():
                    pending.cancel()
        if not started:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": [(b"content-length", str(len(self.rest)).encode())],
                }
            )
        await send({"type": "http.response.body", "body": self.rest})
        self.finished.add(i)


@dataclass
class FakeOllama:
    """A scripted upstream. Unscripted routes answer 404."""

    routes: dict[tuple[str, str], Behaviour] = field(default_factory=dict)
    requests: list[Recorded] = field(default_factory=list)
    release: threading.Event = field(default_factory=threading.Event)
    server: ThreadServer | None = None
    sink: bool = False  # hash request bodies as they arrive instead of storing them

    def script(self, method: str, path: str, behaviour: Behaviour) -> None:
        self.routes[(method, path)] = behaviour

    @property
    def url(self) -> str:
        assert self.server is not None
        return f"http://{LOOPBACK}:{self.server.port}"

    async def _sink(self, scope, receive, send) -> None:
        """Record the request at once, then hash its body chunk by chunk."""
        rec = Recorded(
            scope["method"], scope["raw_path"], scope["query_string"], list(scope["headers"]), b""
        )
        self.requests.append(rec)
        digest = hashlib.sha256()
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                rec.complete = False
                return
            chunk = msg.get("body", b"")
            digest.update(chunk)
            rec.length += len(chunk)
            if not msg.get("more_body"):
                break
        rec.sha256 = digest.hexdigest()
        behaviour = self.routes.get((scope["method"], scope["path"]), status(404))
        await behaviour(send, self, receive)

    async def __call__(self, scope, receive, send) -> None:
        assert scope["type"] == "http"
        if self.sink:
            await self._sink(scope, receive, send)
            return
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        self.requests.append(
            Recorded(
                scope["method"],
                scope["raw_path"],
                scope["query_string"],
                list(scope["headers"]),
                body,
            )
        )
        behaviour = self.routes.get((scope["method"], scope["path"]), status(404))
        await behaviour(send, self, receive)

    def start(self, sock: socket.socket | None = None) -> FakeOllama:
        # Ollama (Go's net/http, no idle timeout set) keeps an idle connection open; uvicorn's
        # 5 s default would close it just as the sidecar's client (httpx: 5 s keep-alive
        # expiry) reuses it after a 5 s wait, such as AS34's re-check, and the read fails
        # (`ReadError` on Windows, run 50153739332). So the fake keeps it past any test's wait.
        self.server = ThreadServer(
            self, sock or reserve_socket(), lifespan="off", keep_alive_s=FAKE_KEEP_ALIVE_S
        ).start()
        return self

    def stop(self) -> None:
        self.release.set()
        if self.server is not None:
            self.server.stop()


def reset_after(headers: list[tuple[bytes, bytes]], *chunks: bytes) -> Behaviour:
    """Send a 200 with these headers and chunks, then return without finishing: uvicorn
    closes the connection, so the sidecar sees the stream break (an upstream reset). With no
    `content-length`, uvicorn chunks the body and never sends the terminating chunk."""

    async def run(send, fake, receive=None):
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        for chunk in chunks:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})

    return run


# --- raw_upstream ---------------------------------------------------------------------------


def read_request(conn: socket.socket) -> bytes:
    """Read one request with a `Content-Length` body (the sidecar always sends one for a
    buffered body), and return it as received."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            return buf
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    while len(body) < length:
        chunk = conn.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def wait_closed(conn: socket.socket) -> None:
    """Block until the peer closes the connection (or STALL_LIMIT_S passes)."""
    try:
        while conn.recv(65536):
            pass
    except OSError:
        pass


class RawUpstream:
    """TD §7 `raw_upstream`: a plain socket server, for faults an ASGI app can't produce (a
    close at once, a malformed status line, broken chunking, a close-delimited body). Each
    connection runs `handler(conn)` in its own thread; the harness closes the socket after
    it. `requests` keeps what `read_request` returned for each connection, and `closed` is
    set once a handler has seen the peer close (through `wait_closed`)."""

    def __init__(self, handler: Callable[[RawUpstream, socket.socket], None]) -> None:
        self.handler = handler
        self.requests: list[bytes] = []
        self.accepted = 0
        self._stop = threading.Event()
        self._sock = reserve_socket()
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self._sock.getsockname()[1]}"

    def read(self, conn: socket.socket) -> bytes:
        request = read_request(conn)
        self.requests.append(request)
        return request

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (TimeoutError, OSError):
                continue
            self.accepted += 1
            threading.Thread(target=self._run, args=(conn,), daemon=True).start()

    def _run(self, conn: socket.socket) -> None:
        conn.settimeout(STALL_LIMIT_S)
        with conn:
            try:
                self.handler(self, conn)
            except OSError:
                pass

    def start(self) -> RawUpstream:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(10)
        self._sock.close()


# --- the gate and the sidecar ---------------------------------------------------------------


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def ready_gate(
    slots: int = 1, *, retry_after_s: int = 15, drain_s: float = 10, max_hold_s: float = 1800
) -> tuple[Gate, FakeClock]:
    """A Gate on a fake clock, already past its startup quarantine."""
    clock = FakeClock()
    gate = Gate(slots, retry_after_s, drain_s, max_hold_s, clock=clock, wall=lambda: 1.7e9)
    clock.advance(drain_s)
    return gate, clock


def all_free(gate: Gate) -> bool:
    return all(s.state is SlotState.FREE for s in gate.slots())


def log_lines(text: str) -> list[dict]:
    """The request lines in captured stdout: JSON lines with `event: "request"` only, so
    another event's line (TD-slice-2's hourly warning) is never counted as a request
    (TD-slice-2 Appendix B)."""
    docs = [json.loads(line) for line in text.splitlines() if line.startswith('{"ts"')]
    return [doc for doc in docs if doc["event"] == "request"]


def key_tables(keys: Sequence[tuple[str, str, str]]) -> str:
    """`[[keys]]` tables for `(id, scope, key)` triples, each with the key's SHA-256, as
    `keygen` prints them (TD-slice-2 §6, §7)."""
    return "".join(
        f'[[keys]]\nid = "{id}"\nscope = "{scope}"\n'
        f'sha256 = "{hashlib.sha256(key.encode("ascii")).hexdigest()}"\n\n'
        for id, scope, key in keys
    )


def limit_tables(limits: Sequence[tuple[str, object]]) -> str:
    """`[[num_ctx_limits]]` tables for `(pattern, max)` pairs (TD-slice-3 §6). Both are
    written with `json.dumps`, which TOML reads alike: `max` as given, so `"1"` (a string) or
    `1.5` can be given to test a refusal, and `pattern` as a quoted string, so one holding a
    `"` or a `\\` reaches the pattern check."""
    return "".join(
        f"[[num_ctx_limits]]\npattern = {json.dumps(pattern)}\nmax = {json.dumps(max_)}\n\n"
        for pattern, max_ in limits
    )


def make_settings(
    ollama_url: str,
    *,
    keys: Sequence[tuple[str, str, str]] = (),
    num_ctx_limits: Sequence[tuple[str, int]] = (),
    **overrides: object,
) -> Settings:
    """Settings for a test sidecar. With no `keys`, unauthenticated test mode, S1's behaviour
    (TD-slice-2 Q12). With `keys`, `(id, scope, key)` triples, written as `[[keys]]` to a
    temporary `SERIATIM_NODE_CONFIG` file, and the flag is not set (TD-slice-2 Appendix B).
    `num_ctx_limits`, `(pattern, max)` pairs, go to that file as `[[num_ctx_limits]]`
    (TD-slice-3 §1 row 8)."""
    env = {"SERIATIM_NODE_OLLAMA_URL": ollama_url, "SERIATIM_NODE_ID": "node-a"}
    if not keys:
        env["SERIATIM_NODE_ALLOW_UNAUTHENTICATED"] = "true"
    env |= {f"SERIATIM_NODE_{k.upper()}": str(v) for k, v in overrides.items()}
    if not keys and not num_ctx_limits:
        return load_settings(env)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "node.toml"
        path.write_text(key_tables(keys) + limit_tables(num_ctx_limits), encoding="utf-8")
        return load_settings(env | {"SERIATIM_NODE_CONFIG": str(path)})


# --- the exposure monitor (TD-slice-4a Appendix B) ------------------------------------------

# Two documentation addresses (RFC 5737), both refusing: a check that passes at once.
PASSING_ADDRESSES = (Address(IPv4Address("192.0.2.10")), Address(IPv4Address("192.0.2.11")))


def refusing_probe(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
    return Outcome.REFUSED, ""


def monitor_for(
    settings: Settings,
    list_addresses: Callable[[], list[Address]],
    probe: Probe,
    *,
    clock: Callable[[], float] = time.monotonic,
    **kw: Any,
) -> ExposureMonitor:
    """A real `ExposureMonitor` over `run_check` with this listing and probe, at the settings'
    port and probe timeout; `kw` goes to the monitor (`interval_s`, `retry_s`, `sleep`)."""
    port = settings.ollama_url.port
    assert port is not None
    timeout_s = settings.exposure_probe_timeout_s

    async def check():
        return await run_check(list_addresses, probe, port=port, timeout_s=timeout_s, clock=clock)

    log = RequestLog(settings.log_level, settings.id)
    return ExposureMonitor(check, log, port=port, probe_timeout_s=timeout_s, clock=clock, **kw)


def passing_monitor(settings: Settings) -> ExposureMonitor:
    """A monitor whose every check passes at once, as every S1 to S3 test assumes."""
    return monitor_for(settings, lambda: list(PASSING_ADDRESSES), refusing_probe)


def fixture_file(path: Path, outcome: str) -> Path:
    """An exposure fixture (TD-slice-4a §2.1) with the two passing addresses, both giving
    `outcome`."""
    entries = [{"address": str(a.ip), "outcome": outcome} for a in PASSING_ADDRESSES]
    path.write_text(json.dumps({"addresses": entries}), encoding="utf-8")
    return path


# --- the capacity sampler (TD-slice-4b Appendix B) -------------------------------------------


def probe_case(file: str, name: str) -> dict[str, Any]:
    """A committed probe case's recording (TD-slice-4b §2.1), as a probe fixture holds it."""
    cases = json.loads((PROBES / file).read_text(encoding="utf-8"))["cases"]
    recorded: dict[str, Any] = cases[name]["recorded"]
    return recorded


# `nvidia-smi` not on PATH, recorded on Linux: `auto` reports `none` on every OS, and no call.
NONE_CASE = ("none.json", "no-nvidia-smi-linux")


def sampler_for(
    settings: Settings, recorded: Mapping[str, Any] | None = None, **kw: Any
) -> CapacitySampler:
    """A real `CapacitySampler` replaying `recorded` (by default `NONE_CASE`) from the start
    at each measurement, with the settings' probe choice, timeout and context, as the lifespan
    builds it; `kw` goes to the sampler (`clock`, `wall`, `max_age_s`)."""
    recording = parse_recording(recorded if recorded is not None else probe_case(*NONE_CASE))
    probe_settings = nvidia.NvidiaSettings(settings.ollama_service, settings.visible())
    measure = measurement(
        lambda: ReplayHost(recording),
        settings.capacity_probe,
        nvidia=functools.partial(nvidia.probe, settings=probe_settings),
        apple=apple.probe,
    )
    context = Context(
        settings.ollama_context_length,
        settings.ollama_kv_cache_type,
        settings.ollama_flash_attention,
    )
    log = RequestLog(settings.log_level, settings.id)
    return CapacitySampler(measure, context, log, timeout_s=settings.capacity_probe_timeout_s, **kw)


def kcap1(doc: dict[str, Any], schema: jsonschema.Draft202012Validator) -> None:
    """The contract's arithmetic (K-CAP): each device's free and usable at most its total; on
    NVIDIA the node's figure and basis the largest device's, the lowest index on a tie; on
    Apple the budget at most the total. And the document valid against `Capacity`, its
    `allOf` branches included."""
    schema.validate(doc)
    for d in doc["devices"]:
        assert d["free_bytes"] <= d["total_bytes"] and d["usable_bytes"] <= d["total_bytes"]
        assert d["other_used_bytes"] == other_used(d)
    if doc["source"] == "apple-metal":
        assert doc["usable_bytes"] <= doc["total_bytes"]
    if doc["source"] == "nvidia-smi":
        best = max(doc["devices"], key=lambda d: (d["usable_bytes"], -d["index"]))
        assert (doc["usable_bytes"], doc["basis"]) == (best["usable_bytes"], best["basis"])
        assert [d["index"] for d in doc["devices"]] == sorted(d["index"] for d in doc["devices"])


def other_used(device: Mapping[str, Any]) -> int | None:
    """A device row's `other_used_bytes` by TD-slice-4c §2.5's rule (#134), from its own
    figures: used less Ollama's share, floored at 0, or null where Ollama's share is."""
    if device["ollama_used_bytes"] is None:
        return None
    return max(0, device["used_bytes"] - device["ollama_used_bytes"])


def drop_other_used(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` with each device's `other_used_bytes` checked against its rule and removed: the
    recorded probe cases' `expected` documents predate the field (AS30)."""
    rows = []
    for d in doc["devices"]:
        row = dict(d)
        assert row.pop("other_used_bytes") == other_used(d)
        rows.append(row)
    return {**doc, "devices": rows}


def probe_fixture_file(path: Path, recorded: Mapping[str, Any] | None = None) -> Path:
    """A probe fixture (TD-slice-4b §2.6): `recorded`, by default `NONE_CASE`'s."""
    doc = recorded if recorded is not None else probe_case(*NONE_CASE)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


# --- the admin switch (TD-slice-4c §3) ---------------------------------------------------------

_STATE_DIRS: list[str] = []
atexit.register(lambda: [shutil.rmtree(d, ignore_errors=True) for d in _STATE_DIRS])


def online_switch(_settings: Settings | None = None) -> AdminSwitch:
    """A started switch over a new temporary state directory that `init-state` has made
    online, as every S1 to S4b test assumes. Test mode's rules apply to the directory whatever the
    settings' keys, since its parents are the temporary directory's."""
    directory = tempfile.mkdtemp(prefix="seriatim-state-")
    _STATE_DIRS.append(directory)
    result = state.init_state(Path(directory), test_mode=True)
    assert result.outcome == "created", result
    switch = AdminSwitch(Path(directory), test_mode=True)
    switch.start()  # for tests that call the app without its lifespan; the lifespan skips it
    return switch


@dataclass
class Sidecar:
    settings: Settings
    app: Any
    server: ThreadServer

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.server.port}"

    @property
    def port(self) -> int:
        return self.server.port

    @property
    def gate(self) -> Any:
        return self.app.gate


def start_sidecar(
    ollama_url: str,
    *,
    gate: Any = None,
    exposure: Callable[[Settings], ExposureMonitor] = passing_monitor,
    capacity: Callable[[Settings], CapacitySampler] = sampler_for,
    admin: Callable[[Settings], AdminSwitch] = online_switch,
    wrap: Callable[[Any], Any] | None = None,
    **overrides: object,
) -> Sidecar:
    """`wrap(app)`, if given, is the ASGI app the server runs (E14 wraps `receive`).
    `exposure(settings)` builds the monitor: by default one that passes (TD-slice-4a
    Appendix B); `capacity(settings)` the sampler: by default `NONE_CASE` replayed
    (TD-slice-4b Appendix B); `admin(settings)` the switch: by default an online one
    (TD-slice-4c §3)."""
    settings = make_settings(ollama_url, **overrides)
    app = create_app(
        settings,
        gate=gate,
        exposure=exposure(settings),
        capacity=capacity(settings),
        admin=admin(settings),
    )
    server = ThreadServer(wrap(app) if wrap else app, reserve_socket(), lifespan="on").start()
    return Sidecar(settings, app, server)


# --- raw sockets ----------------------------------------------------------------------------


@dataclass
class RawResponse:
    status: int
    headers: list[tuple[str, str]]
    body: bytes

    def header(self, name: str) -> list[str]:
        return [v for k, v in self.headers if k == name.lower()]


def read_response(sock: socket.socket) -> RawResponse:
    """Read exactly one response with a `Content-Length` from a keep-alive socket."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise AssertionError(f"the connection closed before a response: {buf!r}")
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = [
        (k.strip().lower(), v.strip()) for k, v in (line.split(":", 1) for line in lines[1:])
    ]
    length = int(next(v for k, v in headers if k == "content-length"))
    while len(body) < length:
        chunk = sock.recv(65536)
        if not chunk:
            raise AssertionError("the connection closed inside a response body")
        body += chunk
    assert len(body) == length, "nothing follows the response on the socket yet"
    return RawResponse(int(lines[0].split()[1]), headers, body)


def raw_connect(port: int, timeout: float = WAIT_S) -> socket.socket:
    return socket.create_connection((LOOPBACK, port), timeout=timeout)


def unanswered(socks: list[socket.socket]) -> bool:
    """No response, or close, has reached any of these sockets yet."""
    if not socks:  # Winsock's select refuses three empty lists
        return True
    readable, _, _ = select.select(socks, [], [], 0)
    return readable == []


def raw_exchange(port: int, data: bytes, timeout: float = 10) -> RawResponse:
    """Send `data` as is and read until the server closes the connection."""
    with socket.create_connection((LOOPBACK, port), timeout=timeout) as s:
        s.sendall(data)
        chunks = []
        while chunk := s.recv(65536):
            chunks.append(chunk)
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = [
        (k.strip().lower(), v.strip()) for k, v in (line.split(":", 1) for line in lines[1:])
    ]
    return RawResponse(int(lines[0].split()[1]), headers, body)


# --- the sidecar as a process ---------------------------------------------------------------

NODE_PREFIX = "SERIATIM_NODE_"
# A sidecar process has this long to listen or to exit. A cold Python start that imports the
# package takes a few seconds on a slow CI runner; a failure still never waits for ever.
PROCESS_S = 30.0

# Runs `python -m seriatim_node` with a test-only trigger (R3): each line on stdin runs
# `gc.collect()` in the sidecar, which then writes GC_DONE to stderr.
GC_DONE = "test-hook: gc collected"
GC_HOOK = f"""
import gc, sys, threading

def watch():
    for _ in sys.stdin:
        gc.collect()
        print({GC_DONE!r}, file=sys.stderr, flush=True)

threading.Thread(target=watch, daemon=True).start()
from seriatim_node.__main__ import run
sys.exit(run())
"""


def process_env(
    ollama_url: str,
    lock_dir: Path,
    port: int,
    fixture: Path,
    probes: Path,
    **overrides: object,
) -> dict[str, str]:
    """The child's environment: this one without any `SERIATIM_NODE_*`, plus test mode (which
    allows the temporary lock directory and both fixtures), the listen port, the upstream, the
    exposure `fixture` (TD-slice-4a Appendix B), the probe fixture `probes` (TD-slice-4b
    Appendix B) and `overrides`, which may name others."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(NODE_PREFIX)}
    settings = {
        "listen_port": port,
        "ollama_url": ollama_url,
        "lock_dir": lock_dir,
        "allow_unauthenticated": "true",
        "id": "node-a",
        "exposure_fixture": fixture,
        "probe_fixture": probes,
    } | overrides
    env |= {NODE_PREFIX + k.upper(): str(v) for k, v in settings.items()}
    env["PYTHONUNBUFFERED"] = "1"
    return env


@dataclass
class SidecarProcess:
    proc: subprocess.Popen
    port: int
    lock_dir: Path
    stderr_path: Path
    spawned_at: float  # time.perf_counter() just before the spawn
    _files: list[IO[bytes]]

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}"

    def stderr(self) -> str:
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")

    def wait_listening(self, timeout: float = PROCESS_S) -> None:
        """Wait until the sidecar answers HTTP; fail if it exits first.

        An accepted connection is not enough: on Windows, straight after a restart on the same
        port, one can be accepted and then reset (#107). `READY_PATH` is answered by the
        sidecar itself (404, or 401 with keys), so it never reaches the upstream or the gate.
        """
        deadline = time.monotonic() + timeout
        while True:
            if self.proc.poll() is not None:
                raise AssertionError(f"the sidecar exited {self.proc.returncode}: {self.stderr()}")
            try:
                resp = httpx.get(self.url + READY_PATH, timeout=1)
                assert resp.headers.get("x-seriatim-node"), resp  # the sidecar, not another server
                return
            except httpx.TransportError:
                if time.monotonic() > deadline:
                    raise AssertionError("the sidecar did not start listening") from None
                time.sleep(0.01)

    def wait_exit(self, timeout: float = PROCESS_S) -> int:
        return self.proc.wait(timeout)

    def collect_garbage(self) -> None:
        """Run `gc.collect()` in a sidecar started with `GC_HOOK`, and wait until it has."""
        assert self.proc.stdin is not None
        self.proc.stdin.write(b"gc\n")
        self.proc.stdin.flush()
        wait_for(lambda: GC_DONE in self.stderr())

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(PROCESS_S)
        self.close_files()

    def close_files(self) -> None:
        for f in self._files:
            f.close()
        self._files.clear()
        if self.proc.stdin is not None:
            self.proc.stdin.close()


def start_process(
    ollama_url: str,
    lock_dir: Path,
    log_dir: Path,
    *,
    port: int | None = None,
    gc_hook: bool = False,
    **overrides: object,
) -> SidecarProcess:
    """Spawn a sidecar on `port` (a fresh one by default). Its stdout and stderr go to files
    in `log_dir`, so a full pipe can never block it. Its exposure fixture, its own file in
    `log_dir` too, has every address refuse, unless `overrides` names another (Q14); its probe
    fixture, likewise its own file, replays `NONE_CASE` (TD-slice-4b CP3)."""
    port = port or closed_port()
    log_dir.mkdir(parents=True, exist_ok=True)
    stem = f"sidecar-{port}-{time.monotonic_ns()}"
    # One fixture per process, written before its spawn and never again, so no child reads a
    # file that a later spawn is rewriting (or, on Windows, holds it open against the write).
    fixture = fixture_file(log_dir / f"{stem}-exposure.json", "refused")
    probes = probe_fixture_file(log_dir / f"{stem}-probe.json")
    if "state_dir" not in overrides:  # an online state, as `init-state` leaves it (TD-slice-4c)
        state_dir = log_dir / f"{stem}-state"
        assert state.init_state(state_dir, test_mode=True).outcome == "created"
        overrides["state_dir"] = state_dir
    out = open(log_dir / f"{stem}.out", "wb")  # closed by close_files
    err_path = log_dir / f"{stem}.err"
    err = open(err_path, "wb")  # closed by close_files
    argv = [sys.executable, "-c", GC_HOOK] if gc_hook else [sys.executable, "-m", "seriatim_node"]
    spawned_at = time.perf_counter()
    proc = subprocess.Popen(  # nosec B603 # a fixed argv: this Python and the package
        argv,
        env=process_env(ollama_url, lock_dir, port, fixture, probes, **overrides),
        stdin=subprocess.PIPE if gc_hook else subprocess.DEVNULL,
        stdout=out,
        stderr=err,
    )
    return SidecarProcess(proc, port, lock_dir, err_path, spawned_at, [out, err])
