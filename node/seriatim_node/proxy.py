"""The proxy: passthrough for every non-Seriatim route (TD-slice-1 §2.3, §3.3, §4, §5).

S1-6 adds the request lifecycle of §3.3 complete: admission, the body read, the disconnect
watcher, the relay, the hold limit, and the shielded `finally` that proves upstream closure
before it ends the lease, then talks to the client. Later PRs add to it without changing that
structure. S1-7 adds the full header strip lists of §4 and `prune_httpx_defaults`. S1-8
adds the request limits: the size limit and the total timeout in `read_body`, and the
`Content-Length` check before admission. S1-9 adds the framing rule for a clean end
(`upstream_framed`, with the bodyless rule first) and the in-stream error record sent before
an abort after the headers (`record_framing`, `stream_error_record`). S1-10 makes the
shielded `finally` survive a second cancellation (`_uninterrupted`), bounds every upstream
close by `close_timeout_s` (the body is read from `resp.stream`, so no close happens inside
the exchange) and logs a failed final write. S1-11 streams blob uploads (`first_chunk`,
`body_stream`): no size limit, an idle timeout between chunks, and 408 `UPLOAD_INTERRUPTED`
once bytes may have reached Ollama. S1-13 completes the request's log line (TD Appendix A):
`wait_ms`, `hold_ms`, `bytes_in` and `bytes_out`, on every path. TD-slice-2's S2-3 adds
`client`, the id of the key the dispatcher authenticated. TD-slice-3's S3-3 adds the `num_ctx`
step between reading the body and sending it (`_check_body`, `BodyRefused`), and the line's
`model`, cut to `num_ctx.MODEL_SHOWN_MAX` characters. TD-slice-4a's S4a-3 adds the exposure
refusals, in the same synchronous step as admission, right before it (§2.4).
"""

from __future__ import annotations

import asyncio
import functools
import json
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, MutableMapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

import anyio
import anyio.lowlevel
import anyio.to_thread
import httpx

from seriatim_node.app import (
    RECORD_KEY,
    ErrorCode,
    ErrorFactory,
    RequestLog,
    client_of,
    new_client,
)
from seriatim_node.config import Settings
from seriatim_node.gate import BLOB_RE, GATED_INFER, Busy, Gate, Kind, Lease, Route, Starting
from seriatim_node.metrics import Registry, model_label, node_registry
from seriatim_node.num_ctx import (
    Ambiguous,
    BadBody,
    Limits,
    OverLimit,
    Parsed,
    Unsupported,
    inspect,
    parse_body,
    shown_model,
)
from seriatim_node.observe import FAILED_OUTCOMES, Record, Results
from seriatim_node.usage import Budget, End, Line, Reading, Tail, event_stream, tail_for, terminal

if TYPE_CHECKING:  # exposure.py imports app.py, as this module does; no cycle at runtime
    from seriatim_node.admin import AdminSwitch
    from seriatim_node.exposure import ExposureMonitor

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
Headers = list[tuple[bytes, bytes]]

# Errors that mean no byte reached Ollama (§3.3 step 4): the slot is freed, and the error is
# replay-safe.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_latency_clock = time.perf_counter  # its own name: tests replace `time` for the hold
LOAD_NS = 500_000_000  # a `load_duration` from here up is a load (TD-slice-4d §2.5)

# The strip lists of TD §4 (ADR-001 §5.3). Names are compared in lower case, and every header
# named in a message's own `Connection` header goes too.
_HOP_BY_HOP = frozenset(
    {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te",
     b"trailer", b"transfer-encoding", b"upgrade"}
)  # fmt: skip
# Request side: also `host`, the credentials, the forwarding headers, every `proxy-*` (ADR-001
# §5.3), the framing the sidecar sets itself, `accept-encoding` (so Ollama never compresses)
# and the client's request id.
_UPSTREAM_DROP = _HOP_BY_HOP | {
    b"host", b"authorization", b"cookie", b"x-api-key", b"content-length", b"accept-encoding",
    b"forwarded", b"x-real-ip", b"x-request-id",
}  # fmt: skip
_UPSTREAM_DROP_PREFIXES = (b"x-seriatim-", b"x-forwarded-", b"proxy-")
# Response side: also the compatibility headers Ollama must not forge, `set-cookie`, `server`,
# Ollama's own request id (H18) and Ollama's `date`, so uvicorn's is the only one.
_DOWNSTREAM_DROP = _HOP_BY_HOP | {
    b"x-resolved-model", b"x-model-digest", b"x-execution-device", b"x-rerouted-from",
    b"x-reroute-reason", b"x-context-clamped", b"set-cookie", b"server", b"x-request-id",
    b"date",
}  # fmt: skip
_DOWNSTREAM_DROP_PREFIXES = (b"access-control-", b"x-seriatim-")
# The headers httpx fills in on every request it builds. They reach Ollama only if the client
# sent them (`accept-encoding` and `connection` never do: both are on the strip list).
HTTPX_DEFAULTS = (b"accept", b"accept-encoding", b"connection", b"user-agent")


# --- clients (TD §2.4, "HTTP clients") ------------------------------------------------------


def new_gated_client(settings: Settings) -> httpx.AsyncClient:
    """One client per gated request, used for one exchange. `aclose()` closes its only
    connection, which is the proof of closure invariant 3 needs. No read or write timeout:
    the hold limit is the only bound."""
    return new_client(
        settings,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        timeout=httpx.Timeout(
            connect=settings.connect_timeout_s,
            read=None,
            write=None,
            pool=settings.connect_timeout_s,
        ),
    )


def new_ungated_client(settings: Settings) -> httpx.AsyncClient:
    """The one client shared by ungated routes, so they can never starve inference."""
    return new_client(
        settings,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        timeout=httpx.Timeout(
            connect=settings.connect_timeout_s,
            read=settings.ungated_read_timeout_s,
            write=settings.ungated_read_timeout_s,
            pool=settings.connect_timeout_s,
        ),
    )


# --- headers (TD §4) ------------------------------------------------------------------------


def connection_tokens(headers: Headers) -> frozenset[bytes]:
    """The header names listed in every `Connection` header, in lower case (H15)."""
    return frozenset(
        token.strip().lower()
        for k, v in headers
        if k.lower() == b"connection"
        for token in v.split(b",")
    )


def _strip(headers: Headers, drop: frozenset[bytes], prefixes: tuple[bytes, ...]) -> Headers:
    """`headers` without the dropped names and prefixes and every header named in
    `Connection`. Order is kept, and a repeated header keeps all its values (H17)."""
    named = connection_tokens(headers)
    return [
        (k, v)
        for k, v in headers
        if (name := k.lower()) not in drop and name not in named and not name.startswith(prefixes)
    ]


def upstream_headers(client_headers: Headers, *, body_len: int | None, request_id: str) -> Headers:
    """The client's headers for Ollama (TD §4): the strip list removed, then the framing, and
    the sidecar's sanitised request id in place of the client's. The framing is the buffered
    body's length; for a streamed body (`body_len` None) it is the client's own
    `Content-Length`, which h11 has validated, or none, and httpx then sends it chunked."""
    length = body_len if body_len is not None else declared_length(client_headers)
    framing = [] if length is None else [(b"content-length", str(length).encode())]
    return [
        *_strip(client_headers, _UPSTREAM_DROP, _UPSTREAM_DROP_PREFIXES),
        *framing,
        (b"x-request-id", request_id.encode()),
    ]


def prune_httpx_defaults(req: httpx.Request, client_headers: Headers) -> None:
    """Delete the defaults httpx added in `build_request`, unless `client_headers` (the headers
    forwarded to Ollama) has them. `host` and the body framing come from httpx too, and stay.
    A `cookie` header is always removed: the cookie jar stores nothing (`NoCookies`), and this
    is the second guard (§2.4)."""
    sent = {k.lower() for k, _ in client_headers}
    for name in HTTPX_DEFAULTS:
        if name not in sent:
            req.headers.pop(name.decode(), None)
    req.headers.pop("cookie", None)


def downstream_headers(
    resp_headers: httpx.Headers, *, gate_value: str, node_id: str, request_id: str
) -> Headers:
    """Ollama's headers for the client (TD §4), then Seriatim's own: each exactly once."""
    return [
        *_strip(resp_headers.raw, _DOWNSTREAM_DROP, _DOWNSTREAM_DROP_PREFIXES),
        (b"x-seriatim-gate", gate_value.encode()),
        (b"x-seriatim-node", node_id.encode()),
        (b"x-request-id", request_id.encode()),
    ]


# --- the end of the response and the in-stream record (TD §3.3 step 5, §4) ----------------

Framing = Literal["ndjson", "sse"]
_RECORD_TYPES: dict[str, Framing] = {"application/x-ndjson": "ndjson", "text/event-stream": "sse"}
_BOUNDARY: dict[Framing, bytes] = {"ndjson": b"\n", "sse": b"\n\n"}


class Unframed(httpx.RemoteProtocolError):
    """The upstream response ended without its framing proving it complete: it had no
    `content-length` or chunking (close-delimited), so a crash would look the same."""


def bodyless(method: str, status: int) -> bool:
    """A response with no body by HTTP's rules: to `HEAD`, or a 1xx, 204 or 304 (S21)."""
    return method == "HEAD" or 100 <= status < 200 or status in (204, 304)


def upstream_framed(method: str, status: int, headers: httpx.Headers, received: int) -> bool:
    """Whether a response whose body iterator ended normally is complete (§3.3 step 5).

    The bodyless rule comes first: a `HEAD` response's `content-length` describes the body a
    `GET` would have had. Otherwise a chunked response is complete (h11 raises if the
    terminating chunk never came, S20), and so is one whose `content-length` the received
    bytes match. A close-delimited response is not."""
    if bodyless(method, status):
        return True
    if "transfer-encoding" in headers:  # h11 accepts only chunked, and checks its end
        return True
    length = headers.get("content-length")
    return length is not None and int(length) == received


def record_framing(resp_headers: httpx.Headers, tail: bytes) -> Framing | None:
    """The record format a broken stream can still end with, or None when a record would
    corrupt the body (§4): only for an NDJSON or SSE body with no `content-length` and no
    content coding, whose last bytes sent end a record (or nothing was sent)."""
    if "content-length" in resp_headers:
        return None
    if resp_headers.get("content-encoding", "identity").strip().lower() != "identity":
        return None
    media = resp_headers.get("content-type", "").split(";")[0].strip().lower()
    framing = _RECORD_TYPES.get(media)
    if framing is None:
        return None
    if tail and not tail.endswith(_BOUNDARY[framing]):
        return None
    return framing


def stream_error_record(framing: Framing, code: str, message: str) -> bytes:
    """One NDJSON line, or one SSE event, carrying a `StreamErrorRecord` (§4)."""
    doc = json.dumps({"error": message, "error_code": code}, separators=(",", ":"))
    if framing == "sse":
        return b"data: " + doc.encode() + b"\n\n"
    return doc.encode() + b"\n"


def _stream_error(outcome: Outcome) -> tuple[ErrorCode, str] | None:
    """The in-stream record's code for an abort after the headers (§5), or None: an internal
    error or a cancellation aborts with no record."""
    if outcome.hold_exceeded:
        return ErrorCode.LOCK_HOLD_EXCEEDED, "the request exceeded the hold limit"
    if isinstance(outcome.error, httpx.TransportError):
        return ErrorCode.UPSTREAM_STREAM_BROKEN, "Ollama's response stream broke"
    return None


# --- the request body and the watcher (TD §3.3 steps 1 and 2) -------------------------------


class ClientGone(Exception):
    """The client disconnected while sending the request body."""


class BodyTooLarge(Exception):
    """The request body grew past `max_body_bytes` while it was being read (413)."""


class BodyTimeout(Exception):
    """The request body had not fully arrived within `body_timeout_s` (408)."""


class BodyRefused(Exception):
    """The `num_ctx` check refused the body before anything was sent upstream (TD-slice-3
    §2.4, §4): one of the three 400s, or the 422 with its `limit` and `hint`."""

    def __init__(self, code: ErrorCode, message: str, extra: dict[str, Any]) -> None:
        super().__init__(message)  # the reply's `error`
        self.code = code
        self.extra = extra


UNSUPPORTED_HINT = "use the native /api/chat (or /api/generate, /api/embed) with options.num_ctx"


def _refusal(exc: ValueError) -> BodyRefused:
    """The reply for an exception of `num_ctx.inspect` (or the parse) (TD-slice-3 §4)."""
    if isinstance(exc, OverLimit):
        hint = f"lower num_ctx to at most {exc.limit} on this node"
        return BodyRefused(
            ErrorCode.NUM_CTX_EXCEEDS_LIMIT, str(exc), {"limit": exc.limit, "hint": hint}
        )
    if isinstance(exc, Unsupported):
        hint = UNSUPPORTED_HINT
        return BodyRefused(ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE, str(exc), {"hint": hint})
    if isinstance(exc, Ambiguous):
        return BodyRefused(ErrorCode.NUM_CTX_AMBIGUOUS, str(exc), {})
    return BodyRefused(ErrorCode.BAD_REQUEST_BODY, str(exc), {})  # BadBody


class UploadInterrupted(Exception):
    """A streamed upload stalled, or its client left, after Ollama was contacted: bytes may
    have reached Ollama, so a retry is not replay-safe (408 `UPLOAD_INTERRUPTED`, §5)."""

    def __init__(self, *, gone: bool) -> None:
        super().__init__("the client left" if gone else "the upload stalled")
        self.gone = gone  # the client left: nobody to answer


def streamed(method: str, raw_path: bytes) -> bool:
    """Whether the request body is streamed rather than buffered: only a blob upload,
    `POST /api/blobs/sha256:<hex>`, which can be gigabytes (§3.3 step 1)."""
    return method == "POST" and BLOB_RE.fullmatch(raw_path) is not None


def declared_length(headers: Headers) -> int | None:
    """The request's `Content-Length`, or None when it has none (a chunked body). h11 has
    already refused a malformed or conflicting value (H28), so the first one is the value."""
    for k, v in headers:
        if k == b"content-length":
            return int(v)
    return None


def has_body(headers: Headers) -> bool:
    """Whether the request declares a body: chunked, or a `Content-Length` above 0. A reply
    sent before such a body is fully read must close the connection, because uvicorn would
    otherwise keep reading the old body, and take a keep-alive retry's bytes as part of it."""
    if any(k == b"transfer-encoding" for k, _ in headers):
        return True
    length = declared_length(headers)
    return length is not None and length > 0


async def read_body(receive: Receive, *, limit: int, timeout_s: float) -> bytes:
    """The whole request body, as received (REQ-20). Raises `BodyTooLarge` as soon as more
    than `limit` bytes have arrived, `BodyTimeout` if the body is not complete `timeout_s`
    after the first `receive()` (a total bound, not reset by each chunk: E8), and `ClientGone`
    on a disconnect."""
    chunks: list[bytes] = []
    size = 0
    with anyio.move_on_after(timeout_s):
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                raise ClientGone
            chunk = msg.get("body", b"")
            size += len(chunk)
            if size > limit:
                raise BodyTooLarge
            chunks.append(chunk)
            if not msg.get("more_body", False):
                return b"".join(chunks)
    raise BodyTimeout  # the loop leaves only by return, raise or the deadline


async def first_chunk(receive: Receive, *, timeout_s: float) -> tuple[bytes, bool]:
    """The first bytes of a streamed body and whether more follow, read **before** Ollama is
    contacted (§3.3 step 1). Raises `BodyTimeout` if no byte (nor the end of the body) has
    arrived within `timeout_s`, and `ClientGone` on a disconnect: both are replay-safe,
    because nothing was sent."""
    with anyio.move_on_after(timeout_s):
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                raise ClientGone
            chunk = msg.get("body", b"")
            more = msg.get("more_body", False)
            if chunk or not more:
                return chunk, more
    raise BodyTimeout  # the loop leaves only by return, raise or the deadline


async def body_stream(
    receive: Receive,
    first: bytes,
    more: bool,
    *,
    timeout_s: float,
    on_end: Callable[[], None],
) -> AsyncIterator[bytes]:
    """The whole streamed body, `first` included, forwarded as it arrives and never collected
    (§3.3 step 1). It is the only caller of `receive()` until the body ends, and calls
    `on_end()` as soon as it has, before the last chunk is yielded, so the watcher can take
    over. Each wait for a chunk has an idle timeout of `timeout_s`. A stall or a disconnect
    raises `UploadInterrupted`, because Ollama has been contacted by now."""
    if not more:
        on_end()
    if first:
        yield first
    while more:
        msg = None
        with anyio.move_on_after(timeout_s):
            msg = await receive()
        if msg is None:
            raise UploadInterrupted(gone=False)
        if msg["type"] == "http.disconnect":
            raise UploadInterrupted(gone=True)
        chunk = msg.get("body", b"")
        more = msg.get("more_body", False)
        if not more:
            on_end()
        if chunk:
            yield chunk


@dataclass
class Outcome:
    """What happened to one request. The `finally` decides on these flags alone (§3.3)."""

    sent_upstream: bool = False
    send_attempted: bool = False  # a connection to Ollama was tried (TD-slice-4d §2.3)
    started: bool = False
    upstream_done: bool = False
    disconnected: bool = False
    hold_exceeded: bool = False
    write_failed: bool = False  # the response's end did not reach the client
    error: Exception | None = None
    resp: httpx.Response | None = None
    status: int | None = None
    tail: bytes = b""
    body_pending: bool = False  # a declared body not yet fully read: a reply must close
    # The log line's measures (TD Appendix A): body bytes received from the client and body
    # bytes the client was sent, counted by `_counted`; and the gate's timing.
    bytes_in: int = 0
    bytes_out: int = 0
    wait_ms: float | None = None  # from the request's arrival to the gate's answer
    admitted_at: float | None = None  # perf_counter() when the slot was taken
    # What the metrics read of the answer (TD-slice-4d §2.3, §2.5)
    reader: Tail | None = None
    first_byte_at: float | None = None
    listed: frozenset[str] | None = None  # `/api/ps`'s labels when the request arrived


def _ms(seconds: float) -> float:
    """Milliseconds, to two decimal places, as the log line gives them."""
    return round(seconds * 1000, 2)


async def _send_whole(
    send: Send, status: int, headers: list[tuple[bytes, bytes]], body: bytes
) -> None:
    """A whole response: the start, then the body in one message."""
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


def _counted(receive: Receive, send: Send, outcome: Outcome) -> tuple[Receive, Send]:
    """`receive` and `send`, counting the body bytes each one carries into `outcome`. A body
    message counts once `send()` has returned, so a failed write adds nothing."""

    async def counted_receive() -> MutableMapping[str, Any]:
        msg = await receive()
        outcome.bytes_in += len(msg.get("body", b""))
        return msg

    async def counted_send(message: MutableMapping[str, Any]) -> None:
        await send(message)
        outcome.bytes_out += len(message.get("body", b""))

    return counted_receive, counted_send


async def watch_disconnect(receive: Receive, outcome: Outcome, scope: anyio.CancelScope) -> None:
    """The only caller of `receive()` once the body is read. A disconnect is recorded first,
    then the exchange is cancelled, so the cancellation is never mistaken for the hold limit."""
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            outcome.disconnected = True
            scope.cancel()
            return


async def _end_reached(receive: Receive, send: Send, *, whole: bool) -> bool:
    """Send a response's final message. False if the client left first: `send()` then returns
    normally, having written nothing, so only `receive()` tells. A disconnect wakes it before
    `send()` returns; the wake of a completed response comes after.

    With no declared length the client needs this message, so `receive()` is waiting before
    the write. A `whole` response was all handed over before it, and a client that has read it
    may close at once: there `receive()` runs only if the write has to wait on a slow client.
    A disconnect the event loop has not yet read is seen by neither."""

    async def left() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass  # the rest of a request body that was never read

    watcher = asyncio.ensure_future(left())
    try:
        if not whole:
            await asyncio.sleep(0)  # up to its wait; it ends here if the client has gone
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return not watcher.done()
    finally:
        watcher.cancel()


async def _uninterrupted(work: Coroutine[Any, Any, None]) -> None:
    """Run `work` to its end in a task of its own, whatever cancels this task meanwhile (S12).

    anyio's shield holds off anyio's own cancellations only. A server shutting down cancels
    the request's task with asyncio's `Task.cancel()`, and a second such call would land
    inside the shielded `finally`, cutting the close proof short and skipping the end of the
    lease. Here it lands on `asyncio.shield`, the work goes on, and the cancellation is
    raised again once the work has ended. The sidecar runs on uvicorn's asyncio loop."""
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


# A refusal before a slot, as `admissions_total` counts it (TD-slice-4d §2.3).
_REFUSED_ADMISSIONS = {
    "busy": "busy",
    "offline": "refused",
    "exposure": "refused",
    "starting": "refused",
}


# --- the proxy (TD §3.3) --------------------------------------------------------------------


class Proxy:
    """An ASGI app for every non-Seriatim route."""

    def __init__(
        self,
        settings: Settings,
        gate: Gate,
        client: httpx.AsyncClient,
        log: RequestLog,
        errors: ErrorFactory,
        limits: Limits | None = None,
        exposure: ExposureMonitor | None = None,
        admin: AdminSwitch | None = None,
        metrics: Registry | None = None,
        listed: Callable[[], frozenset[str] | None] | None = None,
    ) -> None:
        self.listed = listed
        # With no file to write, nothing of an answer is copied or parsed (§2.5)
        self.observing = settings.metrics_textfile_dir is not None
        self.budget = Budget()  # for the long lines of every answer
        # The app passes its own; a proxy a test builds alone counts into one of its own.
        self.metrics = metrics if metrics is not None else node_registry("")
        self.settings = settings
        self.gate = gate
        self.client = client  # shared by ungated routes
        self.log = log
        self.errors = errors
        self.limits = limits  # `settings.limits()`, built once by the app; None: no limits
        # The exposure monitor (TD-slice-4a §2.4). The app always passes its own; None, for a
        # proxy a test builds alone, has no exposure step.
        self.exposure = exposure
        # The admin switch (TD-slice-4c §3). The app always passes its own; None, for a proxy
        # a test builds alone, has no offline step.
        self.admin = admin

    async def _reply(
        self,
        send: Send,
        code: ErrorCode,
        message: str,
        *,
        gate_value: str,
        rid: str,
        close: bool,
        **kw: Any,
    ) -> int:
        """Send an error reply. `close` adds `Connection: close`, for a reply sent before the
        request body was fully read (S1-8)."""
        status, headers, body = self.errors.response(
            code, message, gate_value=gate_value, request_id=rid, **kw
        )
        if close:
            headers = [*headers, (b"connection", b"close")]
        await _send_whole(send, status, headers, body)
        return status

    async def _refuse(
        self,
        send: Send,
        where: dict[str, Any],
        outcome: Outcome,
        result: str,
        code: ErrorCode,
        message: str,
        *,
        close: bool,
        **kw: Any,
    ) -> None:
        """A refusal before any slot is held (413 before admission, 429, 503): the reply, then
        its one line, written whatever the write does (L2), with the bytes `send()` took. A
        failed write is noted on that line, as at the end of an exchange (S1-10)."""
        admission = _REFUSED_ADMISSIONS.get(result)  # the 413 comes before admission
        if admission is not None and where["kind"] == Kind.GATED.value:
            self.metrics.inc("admissions_total", result=admission)
        status, headers, body = self.errors.response(
            code, message, gate_value="ungated", request_id=where["request_id"], **kw
        )
        if close:
            headers = [*headers, (b"connection", b"close")]
        try:
            await _send_whole(send, status, headers, body)
        except Exception as exc:  # the client is gone
            where["client_write_failed"] = True
            where["client_write_failed_reason"] = type(exc).__name__
        except anyio.get_cancelled_exc_class() as exc:  # the write never finished (#237 F7)
            where["client_write_failed"] = True
            where["client_write_failed_reason"] = type(exc).__name__
            raise
        finally:
            self._emit(where, outcome, result, "INFO", status, "none", None)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send, route: Route, request_id: str
    ) -> None:
        arrived = time.perf_counter()
        rid = request_id
        where = {
            "request_id": rid,
            "method": scope["method"],
            "path": scope["raw_path"].decode("latin-1"),
            "kind": route.kind.value,
            "scope": route.scope.value,
            "known": route.known,
            "client": client_of(scope),  # the authenticated key's id (TD-slice-2 §2.5)
            "model": None,  # set once the body is read, if it says (TD-slice-3 §3 step 3)
        }
        outcome = Outcome(body_pending=has_body(scope["headers"]))
        record: Record = scope.get(RECORD_KEY) or Record(Results(self.metrics))
        record.kind = route.kind.value
        if self.listed is not None:
            outcome.listed = self.listed()
        receive, send = _counted(receive, send, outcome)
        lease: Lease | None = None
        req_client: httpx.AsyncClient | None = None
        length = declared_length(scope["headers"])
        too_large = length is not None and length > self.settings.max_body_bytes
        if too_large and not streamed(scope["method"], scope["raw_path"]):  # before admission
            await self._refuse(
                send,
                where,
                outcome,
                "rejected",
                ErrorCode.BODY_TOO_LARGE,
                "the request body is too large",
                close=True,
            )
            return
        if route.kind is Kind.GATED:
            # The admin switch, the exposure refusal, then admission: one synchronous step,
            # with no await between them (TD-slice-4c §3, REQ-19a; TD-slice-4a §2.4).
            if self.admin is not None and self.admin.offline:  # the body is never read
                # No gate was asked, so wait_ms stays null (TD-slice-1 §2.3, Appendix A).
                await self._refuse(
                    send,
                    where,
                    outcome,
                    "offline",
                    ErrorCode.NODE_OFFLINE,
                    "the node is offline: its admin switch is off",
                    close=outcome.body_pending,
                )
                return
            refusal = None if self.exposure is None else self.exposure.refusal()
            if refusal is not None:  # the body is never read (B3); no slot is asked for
                outcome.wait_ms = _ms(time.perf_counter() - arrived)
                await self._refuse(
                    send,
                    where,
                    outcome,
                    "exposure",
                    refusal.code,
                    refusal.message,
                    close=outcome.body_pending,
                    retry_after=refusal.retry_after,
                )
                return
            r = self.gate.try_acquire(where["path"], rid)
            answered = time.perf_counter()
            outcome.wait_ms = _ms(answered - arrived)
            if isinstance(r, Busy):  # the body is never read (B3)
                await self._refuse(
                    send,
                    where,
                    outcome,
                    "busy",
                    ErrorCode.GPU_BUSY,
                    "GPU busy: another request is running on this node",
                    close=outcome.body_pending,
                    retry_after=r.retry_after_s,
                    busy_for_s=round(r.busy_for_s, 1),
                )
                return
            if isinstance(r, Starting):
                await self._refuse(
                    send,
                    where,
                    outcome,
                    "starting",
                    ErrorCode.NODE_STARTING,
                    "the node is starting",
                    close=outcome.body_pending,
                    retry_after=r.retry_after_s,
                )
                return
            lease = r
            outcome.admitted_at = answered
        try:
            if lease is not None:
                req_client = new_gated_client(self.settings)  # inside the try (E16)
            with anyio.move_on_after(self._hold_remaining(lease)) as hold:
                async with anyio.create_task_group() as tg:
                    await self._exchange(
                        scope, receive, send, where, lease, req_client, outcome, tg, record
                    )
                    tg.cancel_scope.cancel()
            outcome.hold_exceeded = hold.cancelled_caught and not outcome.disconnected
        except Exception as exc:  # defence in depth: _exchange never raises one
            outcome.error = outcome.error or exc
        finally:
            try:
                with anyio.CancelScope(shield=True):
                    await _uninterrupted(
                        self._end(receive, send, where, outcome, lease, req_client)
                    )
            finally:
                await self._account(scope, route, outcome, record, arrived)

    async def _end(
        self,
        receive: Receive,
        send: Send,
        where: dict[str, Any],
        outcome: Outcome,
        lease: Lease | None,
        req_client: httpx.AsyncClient | None,
    ) -> None:
        """The `finally` of §3.3: (a) prove upstream closure, (b) end the lease, (c) talk to
        the client, then log. Each awaited step has its own `close_timeout_s` bound."""
        rid = where["request_id"]
        close_failed = False
        # (a) prove upstream closure, within a time bound
        closed = True
        if req_client is not None:
            closed = False
            with anyio.move_on_after(self.settings.close_timeout_s):
                try:
                    await req_client.aclose()
                    closed = True
                except Exception:
                    pass
            close_failed = not closed
        elif outcome.resp is not None:  # ungated: the shared client; no slot at stake
            with anyio.move_on_after(self.settings.close_timeout_s) as ungated_close:
                try:
                    await outcome.resp.aclose()
                except Exception:
                    close_failed = True
            close_failed = close_failed or ungated_close.cancelled_caught
        # (b) end the lease: synchronous, so nothing can block or skip it
        slot_end = "none"
        hold_ms: float | None = None
        if lease is not None:
            if not closed:
                lease.stuck()
                slot_end = "stuck"
            elif outcome.upstream_done or not outcome.sent_upstream:
                lease.finish(clean=True)
                slot_end = "free"
            else:
                lease.finish(clean=False)
                slot_end = "draining"
                self.metrics.inc("drains_total", cause=_drain_cause(outcome))
            assert outcome.admitted_at is not None  # set when the lease was taken
            hold_ms = _ms(time.perf_counter() - outcome.admitted_at)  # until the lease ended
            self.metrics.observe("hold_seconds", hold_ms / 1000)
            self.metrics.inc("admissions_total", result=_admission(outcome))
        # (c) only now talk to the client; a failure here never matters to the slot
        write_failed: str | None = None
        with anyio.move_on_after(self.settings.close_timeout_s) as finishing:
            try:
                await self._finish_response(receive, send, outcome, lease, rid)
            except Exception as exc:
                write_failed = type(exc).__name__
        if finishing.cancelled_caught:
            write_failed = "timeout"
        if write_failed is not None:  # the client is gone or stalled: noted on the one line
            # (L2 wins over §3.3's "log DEBUG" wording; ruled on #60)
            outcome.write_failed = True
            where["client_write_failed"] = True
            where["client_write_failed_reason"] = write_failed
        result, level = _log_outcome(outcome)
        if result == "internal_error" and outcome.error is not None:
            # §5: the traceback goes to the log only, never to the client (E5)
            where["traceback"] = "".join(traceback.format_exception(outcome.error))
        if close_failed:  # REQ-11: CRITICAL when a slot is at stake, else ERROR
            # Only a gated request can be CRITICAL already (the hold limit), so the slot
            # alone decides.
            where["upstream_close_failed"] = True
            level = "CRITICAL" if lease is not None else "ERROR"
        self._emit(where, outcome, result, level, outcome.status, slot_end, hold_ms)

    def _emit(
        self,
        where: dict[str, Any],
        outcome: Outcome,
        result: str,
        level: str,
        status: int | None,
        slot_end: str,
        hold_ms: float | None,
    ) -> None:
        """The request's one log line, with the fields of TD Appendix A in its order."""
        self.log.emit(
            level=level,
            **where,
            outcome=result,
            status=status,
            slot_end=slot_end,
            wait_ms=outcome.wait_ms,
            hold_ms=hold_ms,
            bytes_in=outcome.bytes_in,
            bytes_out=outcome.bytes_out,
        )

    def _hold_remaining(self, lease: Lease | None) -> float | None:
        """Seconds left before the hold limit; None (no limit) for an ungated request."""
        return None if lease is None else lease.remaining_s()

    async def _exchange(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        where: dict[str, Any],
        lease: Lease | None,
        req_client: httpx.AsyncClient | None,
        outcome: Outcome,
        tg: anyio.abc.TaskGroup,
        record: Record,
    ) -> None:
        """Read the body, check it, send it upstream and relay the response. Records every
        failure in `outcome` instead of raising, so the task group only ever sees
        cancellations."""
        rid = where["request_id"]
        watching = False

        def watch() -> None:
            """Start the watcher, once: from then on it is the only caller of `receive()`."""
            nonlocal watching
            if not watching:
                watching = True
                tg.start_soon(watch_disconnect, receive, outcome, tg.cancel_scope)

        def body_ended() -> None:
            outcome.body_pending = False
            watch()

        try:
            content: bytes | AsyncIterator[bytes]
            body_len: int | None = None
            if streamed(scope["method"], scope["raw_path"]):
                # A blob upload: the first chunk before Ollama is contacted, then the rest as
                # it arrives; the watcher starts when the body ends (§3.3 steps 1 and 2).
                first, more = await first_chunk(receive, timeout_s=self.settings.body_timeout_s)
                content = body_stream(
                    receive,
                    first,
                    more,
                    timeout_s=self.settings.body_timeout_s,
                    on_end=body_ended,
                )
            else:
                content = await read_body(
                    receive,
                    limit=self.settings.max_body_bytes,
                    timeout_s=self.settings.body_timeout_s,
                )
                body_len = len(content)
                body_ended()
                if (scope["method"], scope["raw_path"]) in GATED_INFER:  # Q16
                    assert lease is not None  # every GATED_INFER pair is gated
                    await self._check_body(content, scope["raw_path"], where, lease, record)
            client = req_client if req_client is not None else self.client
            query = scope["query_string"]
            url = client.base_url.copy_with(
                raw_path=scope["raw_path"] + (b"?" + query if query else b"")
            )
            headers = upstream_headers(scope["headers"], body_len=body_len, request_id=rid)
            req = client.build_request(scope["method"], url, headers=headers, content=content)
            prune_httpx_defaults(req, headers)
            outcome.sent_upstream = True
            outcome.send_attempted = True
            try:
                resp = await client.send(req, stream=True)
            except _NOT_SENT as exc:
                outcome.sent_upstream = False
                if isinstance(exc, httpx.PoolTimeout):  # nothing was tried
                    outcome.send_attempted = False
                raise
            outcome.resp = resp
            if self.observing:
                outcome.reader = tail_for(resp.status_code, resp.headers, self.budget)
            # Ollama may answer before it has read the whole upload. Nothing reads `receive()`
            # then, so the watcher takes it over (and discards the rest of the body).
            watch()
            relayed = downstream_headers(
                resp.headers,
                gate_value="acquired" if lease is not None else "ungated",
                node_id=self.settings.id,
                request_id=rid,
            )
            if outcome.body_pending:  # the client's body is still unread: close (S1-8)
                relayed.append((b"connection", b"close"))
            await send(
                {"type": "http.response.start", "status": resp.status_code, "headers": relayed}
            )
            outcome.started = True
            outcome.status = resp.status_code
            received = 0
            # The raw bytes, as `aiter_raw()` gives them, but without its close at the end:
            # every upstream close is in step (a), where `close_timeout_s` bounds it (H26).
            # The client is an `AsyncClient`, so its response stream is async.
            async for chunk in cast(httpx.AsyncByteStream, resp.stream):
                if outcome.reader is not None:  # a copy, before the chunk is sent on
                    outcome.reader.feed(chunk)
                    self._check_lines(outcome.reader, record)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
                if chunk and outcome.first_byte_at is None:
                    outcome.first_byte_at = _latency_clock()
                outcome.tail = (outcome.tail + chunk)[-2:]
                received += len(chunk)
            if not upstream_framed(scope["method"], resp.status_code, resp.headers, received):
                raise Unframed("the upstream response was not framed")
            outcome.upstream_done = True
            if outcome.reader is not None:
                outcome.reader.finish()
                self._check_lines(outcome.reader, record)
        except ClientGone:
            outcome.disconnected = True
        except Exception as exc:
            outcome.error = exc

    async def _check_body(
        self,
        body: bytes,
        raw_path: bytes,
        where: dict[str, Any],
        lease: Lease,
        record: Record,
    ) -> None:
        """TD-slice-3 §3 steps 2 to 5: parse in a worker thread, record `model`, then check
        the body if a check applies, raising `BodyRefused`. `body` is never changed: the
        original bytes are what is sent (REQ-7).

        The parse runs in a thread so the event loop can serve other requests (Q12). Its
        bound: CPython's C JSON scanner holds the GIL until it calls back into Python, once
        per object here, so a large flat array or long string still stalls the loop for one
        whole parse (§2.4). `abandon_on_cancel`: the hold limit or a disconnect ends the
        request at the first await after it, without waiting for the thread."""
        parsed: Parsed | BadBody
        try:
            parsed = await anyio.to_thread.run_sync(parse_body, body, abandon_on_cancel=True)
        except BadBody as exc:
            parsed = exc
        # The first await after the parse. A hold limit or a disconnect that fell during it,
        # while the loop could not run, may not have reached this task yet: anyio delivers a
        # cancellation to a task whose awaited result is already in at the task's next await,
        # so it lands here, with nothing sent and the slot freed with no drain.
        await anyio.lowlevel.checkpoint()
        if isinstance(parsed, Parsed):  # read whenever the body says, checked or not (Q3)
            # Stored and logged cut to `MODEL_SHOWN_MAX`; the check reads the whole value.
            model = None if parsed.model is None else shown_model(parsed.model)
            lease.set_model(model)
            record.name = parsed.model  # whole, for the label
            where["model"] = model
        v1 = raw_path.startswith(b"/v1/")
        if not v1 and self.limits is None:
            return  # no check applies: the body goes to Ollama as it is (Q2, Q3; H24)
        if isinstance(parsed, BadBody):
            raise _refusal(parsed)  # on /v1, an empty or non-JSON body too (§3 step 5)
        try:
            inspect(parsed, v1=v1, limits=self.limits)
        except (BadBody, Ambiguous, Unsupported, OverLimit) as exc:
            raise _refusal(exc) from None

    def _check_lines(self, reader: Tail, record: Record) -> None:
        """Note an in-stream error, and check the long lines off the event loop."""
        record.failed = record.failed or reader.failed

        def checked(line: Line, error: bool | None) -> None:
            record.failed = record.failed or bool(error)
            line.release()

        for line in reader.take_pending():
            record.parse(line.has_error, functools.partial(checked, line))

    async def _account(
        self, scope: Scope, route: Route, outcome: Outcome, record: Record, arrived: float
    ) -> None:
        """After the lease has ended: note the result's evidence, read the answer's counts,
        pick the `model` label once and record the latency and usage (TD-slice-4d §2.3)."""
        path = scope["raw_path"]
        ended = _latency_clock()
        result = _log_outcome(outcome)[0]
        status = None if outcome.resp is None else outcome.resp.status_code
        if result in FAILED_OUTCOMES or (status is not None and status >= 500):
            record.failed = True
        answered = result == "ok" and not outcome.write_failed  # else the client left
        record.countable = answered and status is not None and not 400 <= status < 500
        reader, outcome.reader = outcome.reader, None
        reading: Reading | None = None
        try:
            if reader is not None:
                if outcome.upstream_done:
                    reading = await self._read_end(reader.end(), path, record, reader)
                else:
                    reader.close()
            elif self.observing and outcome.upstream_done and outcome.resp is not None:
                stream = event_stream(outcome.resp.headers)
                if status is not None and 200 <= status < 300 and terminal(path, stream):
                    record.unknown = True  # an answer that can't be read
        finally:  # a cancellation records the rest without the counts
            self._record(scope, route, outcome, record, reading, ended - arrived, arrived)

    async def _read_end(
        self, end: End, path: bytes, record: Record, reader: Tail
    ) -> Reading | None:
        """The final record, parsed here or, a long one, in a worker thread, whose verdict
        reaches the record even if the request is cancelled meanwhile."""
        reader.close()  # `end` holds the final line for itself

        def read(reading: Reading | None) -> None:
            if reading is not None:
                record.failed = record.failed or reading.verdict == "failed"
                record.unknown = record.unknown or reading.verdict == "unknown"
            end.release()

        if not end.large():
            reading = end.read(path)
            read(reading)
            return reading
        return await asyncio.shield(record.parse(functools.partial(end.read, path), read))

    def _record(
        self,
        scope: Scope,
        route: Route,
        outcome: Outcome,
        record: Record,
        reading: Reading | None,
        duration: float,
        arrived: float,
    ) -> None:
        gated = route.kind is Kind.GATED
        raw = model_label(record.name) if gated and record.name else "other"
        status = None if outcome.resp is None else outcome.resp.status_code
        verified = record.countable and not (record.failed or record.unknown or record.parses)
        if verified and status is not None and 200 <= status < 300:
            self.metrics.known.add(raw)
        model = record.model = self.metrics.known.label(raw)
        if not outcome.send_attempted:
            return
        kind = route.kind.value
        self.metrics.observe("request_duration_seconds", duration, kind=kind, model=model)
        if outcome.first_byte_at is not None:
            first = outcome.first_byte_at - arrived
            self.metrics.observe("time_to_first_byte_seconds", first, kind=kind, model=model)
        if reading is None or (scope["method"], scope["raw_path"]) not in GATED_INFER:
            return
        if reading.unobserved:
            self.metrics.inc("model_usage_unobserved_total", model=model)
            return
        counts = reading.counts
        for direction, count in (("prompt", counts.prompt), ("completion", counts.completion)):
            if count is not None:
                self.metrics.inc("model_tokens_total", count, model=model, direction=direction)
        if counts.load_ns is not None:
            if counts.load_ns >= LOAD_NS:
                self.metrics.inc("model_loads_total", model=model)
                self.metrics.observe("model_load_seconds", counts.load_ns / 1e9, model=model)
        elif counts.explicit_load and (outcome.listed is None or raw not in outcome.listed):
            self.metrics.inc("model_loads_total", model=model)

    async def _finish_response(
        self, receive: Receive, send: Send, outcome: Outcome, lease: Lease | None, rid: str
    ) -> None:
        """Step (c): the final body message of a clean response, an error reply, or nothing
        (an abort). The lease has already ended."""
        if outcome.disconnected:
            return  # nobody to answer
        if outcome.started:
            if outcome.upstream_done and outcome.error is None and not outcome.hold_exceeded:
                assert outcome.resp is not None  # set before the headers were sent
                whole = "content-length" in outcome.resp.headers
                if not await _end_reached(receive, send, whole=whole):
                    outcome.write_failed = True  # for the result alone: nothing failed to send
                return
            # An abort: a record if the framing allows one, then return without the final
            # message, so uvicorn closes the connection and the client sees it cut short.
            failure = _stream_error(outcome)
            if failure is None:
                return
            assert outcome.resp is not None  # set before the headers were sent
            framing = record_framing(outcome.resp.headers, outcome.tail)
            if framing is not None:
                record = stream_error_record(framing, failure[0].value, failure[1])
                self.metrics.inc("errors_total", error_code=failure[0].value)
                await send({"type": "http.response.body", "body": record, "more_body": True})
            return
        if isinstance(outcome.error, UploadInterrupted) and outcome.error.gone:
            return  # the uploader left: nobody to answer
        gate_value = "acquired" if lease is not None else "ungated"
        reply = _error_reply(outcome)
        if reply is None:
            return  # an external cancellation: nothing to say
        code, message, extra = reply
        if code is ErrorCode.NODE_SATURATED:
            extra = {"retry_after": self.settings.retry_after_s}
        outcome.status = await self._reply(
            send, code, message, gate_value=gate_value, rid=rid, close=outcome.body_pending, **extra
        )


def _error_reply(outcome: Outcome) -> tuple[ErrorCode, str, dict[str, Any]] | None:
    """The error response for a request that ended before `http.response.start` (§5)."""
    err = outcome.error
    if outcome.hold_exceeded:
        return ErrorCode.LOCK_HOLD_EXCEEDED, "the request exceeded the hold limit", {}
    if isinstance(err, BodyRefused):  # the gate header is ErrorFactory's (TD-slice-3 §2.4)
        return err.code, str(err), err.extra
    if isinstance(err, BodyTooLarge):
        return ErrorCode.BODY_TOO_LARGE, "the request body is too large", {}
    if isinstance(err, BodyTimeout):
        return ErrorCode.REQUEST_BODY_TIMEOUT, "the request body did not arrive in time", {}
    if isinstance(err, UploadInterrupted):
        return ErrorCode.UPLOAD_INTERRUPTED, "the upload was interrupted", {}
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout)):
        return ErrorCode.UPSTREAM_UNAVAILABLE, "Ollama is not reachable", {}
    if isinstance(err, httpx.PoolTimeout):
        return ErrorCode.NODE_SATURATED, "the node has no free upstream connection", {}
    if isinstance(err, httpx.TransportError):
        return ErrorCode.UPSTREAM_PROTOCOL_ERROR, "Ollama's response was broken", {}
    if err is not None:
        return ErrorCode.INTERNAL, "internal error", {}
    return None


def _admission(outcome: Outcome) -> str:
    """How a request that took a slot counts in `admissions_total` (TD-slice-4d §2.3)."""
    err = outcome.error
    if isinstance(err, BodyRefused) and err.code is ErrorCode.NUM_CTX_EXCEEDS_LIMIT:
        return "refused"
    return "acquired" if outcome.send_attempted else "rejected"


def _drain_cause(outcome: Outcome) -> str:
    """Why a lease ended other than clean, for `drains_total` (TD-slice-4d §2.3)."""
    if outcome.disconnected:
        return "disconnect"
    if outcome.hold_exceeded:
        return "deadline"
    if isinstance(outcome.error, httpx.TransportError):
        return "upstream_error"
    return "cancel"


def _log_outcome(outcome: Outcome) -> tuple[str, str]:
    """The log line's `outcome` and level (§5)."""
    err = outcome.error
    if outcome.disconnected:
        return "client_disconnect", "INFO"
    if outcome.hold_exceeded:
        return "hold_exceeded", "CRITICAL"
    if isinstance(err, BodyRefused):  # TD-slice-3 Q15
        limited = err.code is ErrorCode.NUM_CTX_EXCEEDS_LIMIT
        return ("num_ctx_limit" if limited else "rejected"), "INFO"
    if isinstance(err, (BodyTooLarge, BodyTimeout)):
        return "rejected", "INFO"
    if isinstance(err, UploadInterrupted):
        return "upload_interrupted", "INFO"
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "upstream_unavailable", "INFO"
    if isinstance(err, httpx.PoolTimeout):
        return "saturated", "INFO"
    if isinstance(err, httpx.TransportError):
        return "upstream_error", "INFO"
    if err is not None:
        return "internal_error", "ERROR"
    if outcome.upstream_done:
        return "ok", "INFO"
    return "cancelled", "INFO"
