"""The sidecar's application module (TD-slice-1 §2.4).

S1-1 adds the error table: `ErrorCode`, `ERROR_TABLE` and `ErrorFactory`. `contract/openapi.yaml`
is the source of truth, and K-OAS3 checks that this table equals its `x-seriatim-codes`.
S1-5 adds `RequestLog`, `create_app` (the dispatcher and `/seriatim/health`) and the health
client. S1-6 hands every other route to the proxy (`proxy.py`). S1-12 adds the singleton
lock (`acquire_singleton`) and `main()`. S1-13 completes the log line (TD Appendix A): each
line has `wait_ms`, `hold_ms`, `bytes_in` and `bytes_out`. TD-slice-2's S2-3 adds the auth
step (`auth.authorise`, `refuse_auth`), `PRINCIPAL_KEY` and the log line's `client`. S2-5 adds
test mode's hourly warning (`RequestLog.event`, `create_app`'s `warn_every_s`). TD-slice-3's
S3-3 gives the proxy the `num_ctx` limits, removes S3-2's `main()` guard, and puts `model: null`
on the lines the dispatcher logs itself after `classify`. TD-slice-4a's S4a-3 wires the
exposure monitor (`exposure.py`): its first check before the listener opens, its loop, health's
exposure reasons and the proxy's refusals; and serves `GET /seriatim/status` (`status.py`)
through a client of its own (`new_status_client`). Both modules import this one, so they are
imported where they are used, as the proxy is.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import http.cookiejar
import json
import logging
import os
import re
import ssl
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypedDict

import anyio
import httpx
import uvicorn
from anyio import sleep  # app's own binding, so A12 patches it without touching anyio.sleep
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route as StarletteRoute

from seriatim_node import __version__, state
from seriatim_node.auth import Decision, Verdict, authorise, keygen
from seriatim_node.config import (
    ALLOW_WARNING,
    ALLOW_WITH_KEYS_WARNING,
    FIXTURE_NEEDS_ALLOW,
    KEYS_VAR,
    LIMITS_VAR,
    NO_KEYS,
    PROBE_FIXTURE_NEEDS_ALLOW,
    ConfigError,
    Settings,
    check_capacity,
    keyring,
    load_settings,
    peer_address,
)
from seriatim_node.gate import SERIATIM_ROUTES, Gate, Kind, PathError, check_raw_path, classify
from seriatim_node.num_ctx import LimitsError
from seriatim_node.pull import pull_command

if TYPE_CHECKING:  # exposure.py imports this module; it is imported at run time where used
    from seriatim_node.admin import AdminSwitch, Light, Result
    from seriatim_node.capacity import CapacitySampler, Host
    from seriatim_node.exposure import CheckResult, ExposureMonitor
    from seriatim_node.metrics import Sources, Writer


class ErrorCode(StrEnum):
    """Exactly the contract's `ErrorCode` enum (ADR-001 §5.4; K-OAS3)."""

    GPU_BUSY = "GPU_BUSY"
    BAD_PATH = "BAD_PATH"
    AUTH_AMBIGUOUS = "AUTH_AMBIGUOUS"
    BAD_REQUEST_BODY = "BAD_REQUEST_BODY"
    NUM_CTX_AMBIGUOUS = "NUM_CTX_AMBIGUOUS"
    NUM_CTX_UNSUPPORTED_ROUTE = "NUM_CTX_UNSUPPORTED_ROUTE"
    NODE_REQUIRED = "NODE_REQUIRED"
    UNKNOWN_TASK = "UNKNOWN_TASK"
    AUTH_MISSING = "AUTH_MISSING"
    AUTH_INVALID = "AUTH_INVALID"
    FORBIDDEN_SCOPE = "FORBIDDEN_SCOPE"
    PEER_NOT_ALLOWED = "PEER_NOT_ALLOWED"
    NOT_FOUND = "NOT_FOUND"
    MODEL_NOT_FOUND = "MODEL_NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    REQUEST_BODY_TIMEOUT = "REQUEST_BODY_TIMEOUT"
    UPLOAD_INTERRUPTED = "UPLOAD_INTERRUPTED"
    BODY_TOO_LARGE = "BODY_TOO_LARGE"
    NUM_CTX_EXCEEDS_LIMIT = "NUM_CTX_EXCEEDS_LIMIT"
    MODEL_SIZE_UNKNOWN = "MODEL_SIZE_UNKNOWN"
    MODEL_NOT_ELIGIBLE = "MODEL_NOT_ELIGIBLE"
    INTERNAL = "INTERNAL"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    UPSTREAM_PROTOCOL_ERROR = "UPSTREAM_PROTOCOL_ERROR"
    NODE_STARTING = "NODE_STARTING"
    NODE_OFFLINE = "NODE_OFFLINE"
    EXPOSURE_UNVERIFIED = "EXPOSURE_UNVERIFIED"
    OLLAMA_EXPOSED = "OLLAMA_EXPOSED"
    NODE_SATURATED = "NODE_SATURATED"
    DISCOVERY_INCOMPLETE = "DISCOVERY_INCOMPLETE"
    SIZE_POLICY_MISSING = "SIZE_POLICY_MISSING"
    GPU_OFFLINE = "GPU_OFFLINE"
    FLEET_UNAVAILABLE = "FLEET_UNAVAILABLE"
    LOCK_HOLD_EXCEEDED = "LOCK_HOLD_EXCEEDED"
    HTTP_VERSION_UNSUPPORTED = "HTTP_VERSION_UNSUPPORTED"
    UPSTREAM_STREAM_BROKEN = "UPSTREAM_STREAM_BROKEN"


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """One row of the error table. `status` is None for an in-stream-only code."""

    status: int | None
    retryable: bool
    replay_safe: bool


_E = ErrorCode
ERROR_TABLE: Mapping[ErrorCode, ErrorSpec] = MappingProxyType(
    {
        _E.GPU_BUSY: ErrorSpec(429, True, True),
        _E.BAD_PATH: ErrorSpec(400, False, True),
        _E.AUTH_AMBIGUOUS: ErrorSpec(400, False, True),
        _E.BAD_REQUEST_BODY: ErrorSpec(400, False, True),
        _E.NUM_CTX_AMBIGUOUS: ErrorSpec(400, False, True),
        _E.NUM_CTX_UNSUPPORTED_ROUTE: ErrorSpec(400, False, True),
        _E.NODE_REQUIRED: ErrorSpec(400, False, True),
        _E.UNKNOWN_TASK: ErrorSpec(400, False, True),
        _E.AUTH_MISSING: ErrorSpec(401, False, True),
        _E.AUTH_INVALID: ErrorSpec(401, False, True),
        _E.FORBIDDEN_SCOPE: ErrorSpec(403, False, True),
        _E.PEER_NOT_ALLOWED: ErrorSpec(403, False, True),
        _E.NOT_FOUND: ErrorSpec(404, False, True),
        _E.MODEL_NOT_FOUND: ErrorSpec(404, False, True),
        _E.METHOD_NOT_ALLOWED: ErrorSpec(405, False, True),
        _E.REQUEST_BODY_TIMEOUT: ErrorSpec(408, True, True),
        _E.UPLOAD_INTERRUPTED: ErrorSpec(408, True, False),
        _E.BODY_TOO_LARGE: ErrorSpec(413, False, True),
        _E.NUM_CTX_EXCEEDS_LIMIT: ErrorSpec(422, False, True),
        _E.MODEL_SIZE_UNKNOWN: ErrorSpec(422, False, True),
        _E.MODEL_NOT_ELIGIBLE: ErrorSpec(422, False, True),
        _E.INTERNAL: ErrorSpec(500, True, False),
        _E.UPSTREAM_UNAVAILABLE: ErrorSpec(502, True, True),
        _E.UPSTREAM_PROTOCOL_ERROR: ErrorSpec(502, True, False),
        _E.NODE_STARTING: ErrorSpec(503, True, True),
        _E.NODE_OFFLINE: ErrorSpec(503, False, True),
        _E.EXPOSURE_UNVERIFIED: ErrorSpec(503, True, True),
        _E.OLLAMA_EXPOSED: ErrorSpec(503, False, True),
        _E.NODE_SATURATED: ErrorSpec(503, True, True),
        _E.DISCOVERY_INCOMPLETE: ErrorSpec(503, True, True),
        _E.SIZE_POLICY_MISSING: ErrorSpec(503, False, True),
        _E.GPU_OFFLINE: ErrorSpec(503, False, True),
        _E.FLEET_UNAVAILABLE: ErrorSpec(503, True, True),
        _E.LOCK_HOLD_EXCEEDED: ErrorSpec(504, True, False),
        _E.HTTP_VERSION_UNSUPPORTED: ErrorSpec(505, False, True),
        _E.UPSTREAM_STREAM_BROKEN: ErrorSpec(None, True, False),
    }
)
del _E

# X-Seriatim-Gate for codes whose value never depends on the call site (TD §5): `busy` only
# for GPU_BUSY, and `refused` for the refusals given before Ollama is contacted (SPEC REQ-37).
_FIXED_GATE: Mapping[ErrorCode, str] = MappingProxyType(
    {
        ErrorCode.GPU_BUSY: "busy",
        ErrorCode.NODE_STARTING: "refused",
        ErrorCode.NODE_OFFLINE: "refused",
        ErrorCode.EXPOSURE_UNVERIFIED: "refused",
        ErrorCode.OLLAMA_EXPOSED: "refused",
        ErrorCode.NUM_CTX_EXCEEDS_LIMIT: "refused",
    }
)
# Every other code is `acquired` when a slot was taken, otherwise `ungated`.
_CALLER_GATES = frozenset({"acquired", "ungated"})
# The optional ErrorEnvelope properties a call site may add (contract: additionalProperties
# is false, so any other key would make the body invalid).
_EXTRA_FIELDS = frozenset({"busy_for_s", "limit", "hint", "nodes"})

Headers = list[tuple[bytes, bytes]]


class ErrorFactory:
    """Builds every 4xx and 5xx the sidecar produces (TD §5, "Building error responses").

    `retryable` and `replay_safe` always come from `ERROR_TABLE`, never from the call site.
    """

    def __init__(self, node_id: str, made: Callable[[ErrorCode], None] | None = None) -> None:
        self.node_id = node_id
        self.made = made  # told each code answered, for `errors_total` (TD-slice-4d §2.3)

    def response(
        self,
        code: ErrorCode,
        message: str,
        *,
        retry_after: int | None = None,
        gate_value: str,
        request_id: str,
        **extra: object,
    ) -> tuple[int, Headers, bytes]:
        """Return `(status, headers, body)` for an `ErrorEnvelope` response.

        `gate_value` (`acquired` or `ungated`) is used unless the code fixes the gate header
        itself (`busy` for GPU_BUSY, `refused` for the pre-Ollama refusals). `Retry-After` is
        sent, and `retry_after` set in the body, whenever `retry_after` is given.
        """
        spec = ERROR_TABLE[code]
        if spec.status is None:
            raise ValueError(f"{code} is an in-stream record, not a response")
        gate = _FIXED_GATE.get(code)
        if gate is None:
            if gate_value not in _CALLER_GATES:
                raise ValueError(f"gate_value must be acquired or ungated, not {gate_value!r}")
            gate = gate_value
        unknown = set(extra) - _EXTRA_FIELDS
        if unknown:
            raise ValueError(f"not ErrorEnvelope fields: {sorted(unknown)}")
        if retry_after is not None and (
            isinstance(retry_after, bool) or not isinstance(retry_after, int) or retry_after < 0
        ):
            raise ValueError(f"retry_after must be a whole number of seconds, not {retry_after!r}")

        envelope: dict[str, object] = {
            "error": message,
            "error_code": code.value,
            "retryable": spec.retryable,
            "replay_safe": spec.replay_safe,
        }
        if retry_after is not None:
            envelope["retry_after"] = retry_after
        envelope["source"] = "sidecar"
        envelope["node"] = self.node_id
        envelope.update(extra)
        body = json.dumps(envelope, separators=(",", ":"), allow_nan=False).encode()

        headers: Headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        if retry_after is not None:
            headers.append((b"retry-after", str(retry_after).encode()))
        headers += [
            (b"x-seriatim-gate", gate.encode()),
            (b"x-seriatim-node", self.node_id.encode()),
            (b"x-request-id", request_id.encode()),
        ]
        if self.made is not None:
            self.made(code)
        return spec.status, headers, body


# --- The request log (SPEC REQ-22) -----------------------------------------------------------

_LEVELS: Mapping[str, int] = MappingProxyType(
    {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
)


class RequestLog:
    """One JSON line per request to stdout (REQ-22; TD Appendix A), and the lines of other
    events in the same format (TD-slice-2 §2.4, Appendix A).

    A request's line is written only when its `level` is at or above the configured one, so
    health requests, logged at `DEBUG`, add nothing at the default `INFO` (HL9). An `event`
    line is written whatever the level (test mode's warning, REQ-15; TD-slice-2 §2.4).
    """

    def __init__(self, level: str, node_id: str, wall: Callable[[], float] = time.time) -> None:
        self._threshold = _LEVELS[level]
        self._node = node_id
        self._wall = wall

    def emit(self, *, level: str = "INFO", **fields: object) -> None:
        """A request's line, `event` set to `request`, if `level` reaches the threshold."""
        if _LEVELS[level] < self._threshold:
            return
        self.event("request", level=level, **fields)

    def event(self, name: str, *, level: str, **fields: object) -> None:
        """One line with `event` set to `name`, whatever the configured level: `ts`, `level`,
        `event`, then `fields`, then `node`."""
        ms = int(self._wall() * 1000)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000))
        line = {
            "ts": f"{stamp}.{ms % 1000:03d}Z",
            "level": level,
            "event": name,
            **fields,
            "node": self._node,
        }
        # Resolved at each call, so a redirected or captured stdout is honoured.
        sys.stdout.write(json.dumps(line, separators=(",", ":")) + "\n")
        sys.stdout.flush()


# --- HTTP clients (TD §2.4) ------------------------------------------------------------------


class NoCookies(http.cookiejar.CookieJar):
    """A cookie jar that stores nothing, so a `Set-Cookie` from Ollama is never replayed."""

    def __init__(self) -> None:
        super().__init__(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))


# The TLS context every upstream client shares, built once at import (#183). Without it, httpx
# builds a default context for every client, parsing the CA bundle on the event loop, and every
# gated request gets its own client. The upstream is always plain `http://` (config allows no
# other scheme), so the context is never used. It loads no CA bundle and keeps the client
# defaults (certificate and host name checked), so a TLS upstream would fail closed, never pass
# unverified.
UPSTREAM_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def new_client(
    settings: Settings, *, limits: httpx.Limits, timeout: httpx.Timeout
) -> httpx.AsyncClient:
    """An upstream client with the settings every client shares (TD §2.4)."""
    return httpx.AsyncClient(
        base_url=str(settings.ollama_url),
        http1=True,
        http2=False,
        trust_env=False,
        follow_redirects=False,
        headers={},
        cookies=NoCookies(),
        verify=UPSTREAM_TLS,
        limits=limits,
        timeout=timeout,
    )


def new_health_client(settings: Settings) -> httpx.AsyncClient:
    """The health client: one connection, every phase bounded by the probe timeout."""
    return new_client(
        settings,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        timeout=httpx.Timeout(settings.health_probe_timeout_s),
    )


def new_status_client(settings: Settings) -> httpx.AsyncClient:
    """Status's own client (TD-slice-4a §2.3): two connections, one for each of its reads, so
    neither proxied traffic nor health can delay status, and status can't delay health."""
    return new_client(
        settings,
        limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
        timeout=httpx.Timeout(settings.health_probe_timeout_s),
    )


# --- The dispatcher and health (TD §2.4, §3.4) -----------------------------------------------

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

_REQUEST_ID_RE = re.compile(rb"[A-Za-z0-9._-]{1,128}")  # used with fullmatch
_RID_KEY = "seriatim.request_id"  # where the dispatcher leaves the request id in the scope
# Where the dispatcher leaves the request's `auth.Principal` (None in test mode and on health)
# once auth has passed, for the handlers after it (TD-slice-2 §2.4).
PRINCIPAL_KEY = "seriatim.principal"
# Where `_health` and `_status` leave their status for the log line.
_STATUS_KEY = "seriatim.response_status"
RECORD_KEY = "seriatim.record"  # the request's `observe.Record`, for the proxy
_SERIATIM_OUTCOMES: Mapping[int | None, str] = MappingProxyType({200: "ok", 503: "degraded"})
# The log line's gate timing for a request no gate was asked about (TD Appendix A).
_NO_GATE: Mapping[str, None] = MappingProxyType({"wait_ms": None, "hold_ms": None})


class _Where(TypedDict, total=False):
    """The route's fields on a dispatcher line (TD Appendix A), passed to `reply` as log
    fields. `client` is added once auth has allowed the request, then `model`, always null:
    the dispatcher never reads a body (TD-slice-3 §2.4)."""

    path: str
    kind: str
    scope: str
    known: bool
    client: str | None
    model: None


class _EnvelopeExtra(TypedDict, total=False):
    """Optional `ErrorEnvelope` fields that `reply` adds to the body."""

    hint: str


def request_id_from(headers: list[tuple[bytes, bytes]]) -> str:
    """Keep the client's `X-Request-Id` only if there is exactly one and it is valid; else a
    fresh `uuid4().hex` (TD §2.4 step 2)."""
    values = [v for k, v in headers if k.lower() == b"x-request-id"]
    if len(values) == 1 and _REQUEST_ID_RE.fullmatch(values[0]):
        return values[0].decode()
    return uuid.uuid4().hex


def client_of(scope: Scope) -> str | None:
    """The log line's `client`: the id of the key the request was authenticated with, or None
    (test mode, health, or a scope the dispatcher has not authorised) (TD-slice-2 §2.4)."""
    principal = scope.get(PRINCIPAL_KEY)
    return None if principal is None else principal.id


# Each refused verdict's code and log `outcome`, all at INFO (TD-slice-2 §2.4, Q15).
_AUTH_REFUSALS: Mapping[Verdict, tuple[ErrorCode, str]] = MappingProxyType(
    {
        Verdict.AMBIGUOUS: (ErrorCode.AUTH_AMBIGUOUS, "rejected"),
        Verdict.MISSING: (ErrorCode.AUTH_MISSING, "unauthenticated"),
        Verdict.INVALID: (ErrorCode.AUTH_INVALID, "unauthenticated"),
        Verdict.FORBIDDEN: (ErrorCode.FORBIDDEN_SCOPE, "forbidden"),
    }
)
# Fixed strings only: a refusal never echoes a header, a key, its hash or a scheme.
_AUTH_MESSAGES: Mapping[Verdict, str] = MappingProxyType(
    {
        Verdict.MISSING: "a Bearer key is required",
        Verdict.INVALID: "the key is not valid",
    }
)
X_API_KEY_HINT = "X-API-Key is not accepted; send Authorization: Bearer <key>"  # Q11
_WWW_AUTHENTICATE = (b"www-authenticate", b"Bearer")  # the contract's `Unauthorized` response


class SentBytes:
    """A `send` that counts the body bytes of each message once `send()` has returned, so a
    write that failed adds nothing (the log's `bytes_out`, TD Appendix A). `failed` names the
    exception a write raised, so the caller can tell the client going from its own error."""

    def __init__(self, send: Send) -> None:
        self._send = send
        self.count = 0
        self.failed: str | None = None

    async def __call__(self, message: MutableMapping[str, Any]) -> None:
        try:
            await self._send(message)
        except Exception as exc:
            self.failed = type(exc).__name__
            raise
        self.count += len(message.get("body", b""))


def note_write_failed(fields: dict[str, object], reason: str) -> None:
    """A failed write to the client goes on the request's own line, never a line of its own
    (L2 wins over §3.3's "log DEBUG" wording; ruled on #60)."""
    fields["client_write_failed"] = True
    fields["client_write_failed_reason"] = reason


async def _send_response(
    send: Send, status: int, headers: list[tuple[bytes, bytes]], body: bytes
) -> None:
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body, "more_body": False})


class _Dispatcher:
    """The ASGI callable `create_app` returns. It sees every request before Starlette."""

    def __init__(
        self,
        settings: Settings,
        gate: Gate | None,
        client: httpx.AsyncClient | None,
        warn_every_s: float,
        exposure: ExposureMonitor | None,
        capacity: CapacitySampler | None,
        admin: AdminSwitch | None = None,
    ) -> None:
        self.settings = settings
        self.warn_every_s = warn_every_s
        try:  # None only in unauthenticated test mode (TD-slice-2 §2.4)
            self.keyring = keyring(settings)
        except ValueError as e:  # only from `Settings` built directly: names ids, never hashes
            raise ConfigError(f"{KEYS_VAR}: {e}") from None
        try:  # None with no limits: nothing is checked (TD-slice-3 §2.2)
            self.limits = settings.limits()
        except LimitsError as e:  # likewise only from `Settings` built directly
            raise ConfigError(f"{LIMITS_VAR}{e.where}: {e}") from None
        self.gate = gate
        self.client = client  # the shared ungated client; the lifespan creates it if None
        self.health_client: httpx.AsyncClient | None = None
        self.status_client: httpx.AsyncClient | None = None
        self.exposure = exposure  # the lifespan builds the real monitor if None
        self.capacity = capacity  # the lifespan builds the real sampler if None
        self.admin = admin  # the lifespan builds the real switch if None (TD-slice-4c §3)
        from seriatim_node.metrics import SIDECAR_CODES, node_registry  # it imports this module
        from seriatim_node.observe import Results  # likewise

        # Counted always; written only when a textfile directory is set (TD-slice-4d §4).
        self.metrics = registry = node_registry(__version__)
        self.sources: Sources | None = None  # the gauges' reads, only with a textfile directory
        self.results = Results(registry)

        def made(code: ErrorCode) -> None:
            if code.value in SIDECAR_CODES:  # a metric never breaks a reply
                registry.inc("errors_total", error_code=code.value)

        self.errors = ErrorFactory(settings.id, made)
        self.log = RequestLog(settings.log_level, settings.id)
        self.proxy: Any = None  # set by the lifespan, which runs before any request
        # The dispatcher has already refused every other method (405), so the route lists none.
        self._router = Starlette(
            routes=[
                StarletteRoute("/seriatim/health", self._health),
                StarletteRoute("/seriatim/status", self._status),
            ],
            lifespan=self._lifespan,
        )

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app: Starlette) -> AsyncIterator[None]:
        s = self.settings
        # proxy.py imports this module, so it is imported here rather than at the top.
        from seriatim_node.admin import AdminSwitch
        from seriatim_node.proxy import Proxy, new_ungated_client

        if self.gate is None:  # a new Gate starts in its startup quarantine (REQ-12a)
            self.gate = Gate(s.slots, s.retry_after_s, s.drain_s, s.max_hold_s)
        if self.admin is None:
            self.admin = AdminSwitch(s.state_dir, test_mode=s.allow_unauthenticated)
        # TD-slice-4c §3: the state is read before the proxy exists and before uvicorn opens
        # its listener, so no request is admitted on a state not yet read. A test's injected
        # switch may have started already.
        if not self.admin.started:
            self.admin.start()
        owned = self.client is None
        client = new_ungated_client(s) if self.client is None else self.client
        self.client = client
        monitor = self.exposure if self.exposure is not None else self._new_monitor()
        self.exposure = monitor
        if self.capacity is None:  # it measures on the first status request, not now (§2.5)
            self.capacity = self._new_sampler()
        self.health_client = new_health_client(s)
        self.status_client = new_status_client(s)
        self.proxy = Proxy(
            s,
            self.gate,
            client,
            self.log,
            self.errors,
            self.limits,
            monitor,
            self.admin,
            self.metrics,
            self._listed,
        )
        # The light reads the gate, and the unloader calls Ollama on the upstream client and
        # reads the GPU through the sampler (TD-slice-4c §2.3); a test's injected switch keeps
        # its gate, client and sampler, but its re-check interval is always the setting.
        admin = self.admin
        if admin.gate is None:
            admin.gate = self.gate
        if admin.ollama is None:
            admin.ollama = client
        if admin.capacity is None:  # red waits for the GPU confirmed free (#306 F13)
            admin.capacity = self.capacity
        admin.recheck_s = s.unload_recheck_s  # the setting, injected switch or not (S4c-3d)
        # The operator's word that the node has no GPU, so nothing to wait for (#313, #317
        # F2). A pinned `none` only turns the probe off, and a GPU may still be there.
        if s.capacity_probe == "cpu-only":
            admin.no_gpu = True
        writer = self._new_writer()
        try:
            async with anyio.create_task_group() as tasks:
                if s.allow_unauthenticated:  # keys or not (TD-slice-2 S2-R1)
                    tasks.start_soon(self._warn_allow_unauthenticated)
                # REQ-19 (TD-slice-4a Q2): before `yield`, since uvicorn opens its listener only
                # once the startup has completed, so no request arrives before a first result.
                await monitor.first_check()
                tasks.start_soon(monitor.run)
                tasks.start_soon(admin.run_unloader)
                if writer is not None:
                    assert self.sources is not None  # made with the writer
                    tasks.start_soon(self.sources.run_ollama)
                    tasks.start_soon(self.sources.run_capacity)
                    tasks.start_soon(writer.run)
                yield
                tasks.cancel_scope.cancel()  # shutdown: no line after it
        finally:
            self.results.flush()  # before the last snapshot (TD-slice-4d §2.3)
            if writer is not None:  # after the tasks: the last write says `up 0`
                await writer.close(s.close_timeout_s)
            await self.health_client.aclose()
            await self.status_client.aclose()
            if self.sources is not None:
                await self.sources.client.aclose()
            if owned:
                await client.aclose()

    def _listed(self) -> frozenset[str] | None:
        return None if self.sources is None else self.sources.listed()

    def _new_writer(self) -> Writer | None:
        """The metrics file's writer (TD-slice-4d §2.2), or None when no directory is set."""
        directory = self.settings.metrics_textfile_dir
        if directory is None:
            return None
        from seriatim_node import metrics  # it imports this module

        registry = self.metrics
        gate, admin, exposure, capacity = self.gate, self.admin, self.exposure, self.capacity
        assert gate is not None and admin is not None  # the lifespan
        assert exposure is not None and capacity is not None  # likewise
        sources = self.sources = metrics.Sources(
            gate,
            admin,
            exposure,
            capacity,
            new_status_client(self.settings),  # two connections of its own
            self.settings.health_probe_timeout_s,
            self.log,
            known=registry.known,
        )

        def snapshot(up: bool) -> bytes:
            return registry.render([*metrics.liveness(up, time.time()), *sources.gauges()])

        return metrics.Writer(directory, snapshot, time.monotonic, anyio.sleep, log=self.log)

    def _new_monitor(self) -> ExposureMonitor:
        """The real monitor (TD-slice-4a §2.3): the node's own addresses and TCP probes, or
        test mode's fixture when one is set (Q14), at the configured probe timeout."""
        from seriatim_node import exposure as ex  # it imports this module

        s = self.settings
        port = s.ollama_url.port
        assert port is not None  # load_settings requires an explicit port; pydantic fills http's
        timeout_s = s.exposure_probe_timeout_s
        list_addresses: Callable[[], list[ex.Address]] = ex.system_addresses
        probe: ex.Probe = ex.probe
        if s.exposure_fixture is not None:
            list_addresses, probe = ex.fixture_source(s.exposure_fixture)

        async def check() -> CheckResult:
            return await ex.run_check(
                list_addresses, probe, port=port, timeout_s=timeout_s, clock=time.monotonic
            )

        return ex.ExposureMonitor(check, self.log, port=port, probe_timeout_s=timeout_s)

    def _new_sampler(self) -> CapacitySampler:
        """The real sampler (TD-slice-4b §2.5): over the one `RealHost`, or, when test mode's
        probe fixture is set, over a new `ReplayHost` of it at each measurement, so the file is
        read each time and a missing or malformed one is that report's `ReplayError` (CP3)."""
        from seriatim_node import apple, nvidia  # they import capacity.py, as host.py does
        from seriatim_node import capacity as cap
        from seriatim_node.host import RealHost  # it imports status.py, which imports this

        s = self.settings
        fixture = s.probe_fixture
        new_host: Callable[[], Host]
        if fixture is not None:

            def new_host() -> Host:
                return cap.ReplayHost(cap.load_recording(fixture))

        else:
            real = RealHost(str(s.ollama_url))

            def new_host() -> Host:
                return real

        probe_settings = nvidia.NvidiaSettings(s.ollama_service, s.visible())
        measure = cap.measurement(
            new_host,
            s.capacity_probe,
            nvidia=functools.partial(nvidia.probe, settings=probe_settings),
            apple=apple.probe,
        )
        context = cap.Context(
            s.ollama_context_length, s.ollama_kv_cache_type, s.ollama_flash_attention
        )
        return cap.CapacitySampler(measure, context, self.log, timeout_s=s.capacity_probe_timeout_s)

    async def _warn_allow_unauthenticated(self) -> None:
        """Test mode's `WARNING` line, at startup and then every `warn_every_s` until the
        lifespan cancels it (REQ-15; TD-slice-2 §2.4, Q14). It never touches the gate."""
        message = ALLOW_WARNING if self.keyring is None else ALLOW_WITH_KEYS_WARNING
        while True:
            self.log.event("allow_unauthenticated", level="WARNING", message=message)
            await sleep(self.warn_every_s)

    async def reply(
        self,
        send: Send,
        code: ErrorCode,
        message: str,
        *,
        request_id: str,
        method: str,
        log_level: str = "INFO",
        outcome: str = "rejected",
        extra_headers: list[tuple[bytes, bytes]] | None = None,
        envelope: _EnvelopeExtra | None = None,
        bytes_in: int = 0,
        **log_fields: object,
    ) -> None:
        """Send an ungated error response and log it (`slot_end` is `none`: no slot). The
        dispatcher never reads the body, and no gate was asked. The line is written whatever
        the write does, with the body bytes actually sent (L2). `envelope` holds optional
        `ErrorEnvelope` fields, such as the 401's `hint`. `bytes_in` is the body bytes the
        caller read before refusing: only the switch reads one (TD-slice-4c §2.6)."""
        status, headers, body = self.errors.response(
            code,
            message,
            gate_value="ungated",
            request_id=request_id,
            **(envelope or _EnvelopeExtra()),
        )
        sent = SentBytes(send)
        cancelling = False
        try:
            await _send_response(sent, status, headers + (extra_headers or []), body)
        except Exception as exc:  # only a write can raise: the client is gone (S1-10)
            note_write_failed(log_fields, type(exc).__name__)
        except anyio.get_cancelled_exc_class() as exc:  # the write never finished (L2, #237 F7)
            note_write_failed(log_fields, type(exc).__name__)
            cancelling = True
            raise
        finally:
            try:
                self.log.emit(
                    level=log_level,
                    request_id=request_id,
                    method=method,
                    **log_fields,
                    outcome=outcome,
                    status=status,
                    slot_end="none",
                    **_NO_GATE,
                    bytes_in=bytes_in,
                    bytes_out=sent.count,
                )
            except Exception:  # a line that can't be written never replaces a cancellation
                if not cancelling:
                    raise

    async def refuse_auth(
        self,
        send: Send,
        decision: Decision,
        *,
        request_id: str,
        method: str,
        headers: list[tuple[bytes, bytes]],
        where: _Where,
    ) -> None:
        """The 400, 401 or 403 for a refused `decision` (TD-slice-2 §2.4), through `reply`: one
        response, one line. It is sent before the body is read, so a request with a body gets
        `Connection: close` (TD-slice-1 H29). The line's `client` is the refused key's id on a
        403, and null on a 400 or 401, where no key was accepted."""
        # proxy.py imports this module, so it is imported here rather than at the top.
        from seriatim_node.proxy import has_body

        verdict = decision.verdict
        code, outcome = _AUTH_REFUSALS[verdict]
        # Each 401 challenges for a Bearer key; the 400 and the 403 do not.
        extra = [_WWW_AUTHENTICATE] if ERROR_TABLE[code].status == 401 else []
        if verdict is Verdict.AMBIGUOUS:
            message = f"ambiguous credentials: {decision.reason}"  # one of auth.py's 3 reasons
        elif verdict is Verdict.FORBIDDEN:  # names the scope the route needs (TD-slice-4c §2.4)
            message = f"this route needs the {where['scope']} scope"
        else:
            message = _AUTH_MESSAGES[verdict]
        hinted = verdict is Verdict.MISSING and decision.api_key_seen
        envelope: _EnvelopeExtra | None = {"hint": X_API_KEY_HINT} if hinted else None
        if has_body(headers):
            extra.append((b"connection", b"close"))
        principal = decision.principal
        await self.reply(
            send,
            code,
            message,
            request_id=request_id,
            method=method,
            outcome=outcome,
            extra_headers=extra,
            envelope=envelope,
            **where,
            client=None if principal is None else principal.id,
            model=None,  # the body is never read (TD-slice-3 §2.4)
        )

    async def _seriatim_route(
        self, scope: Scope, receive: Receive, send: Send, where: _Where
    ) -> None:
        """`GET /seriatim/health` or `GET /seriatim/status` through Starlette, then its one
        line, at `DEBUG`, once the response has been sent (or its write has failed): the
        handler leaves the status in the scope, and `bytes_out` counts what `send()` took.
        Only a pure write failure is swallowed: one after the handler returned. If the handler
        itself raised, Starlette's 500 is what failed to send, and its send error carries the
        handler's error as its `__context__`, so that error still propagates, with the write
        noted on the line. `where` gives the route's fields: health's `scope` is `none` and
        its `client` null (it reads no credentials, TD-slice-2 S2-R5); status's are `infer`
        and the key's id (TD-slice-4a §2.3). Neither reads a body, so `model` is null."""
        sent = SentBytes(send)
        fields: dict[str, object] = {}
        try:
            await self._router(scope, receive, sent)
        except Exception:
            if sent.failed is None:
                raise
            note_write_failed(fields, sent.failed)  # the client is gone (S1-10)
            if scope.get(_STATUS_KEY) is None:  # the handler broke first: keep its traceback
                raise
        finally:
            status = scope.get(_STATUS_KEY)  # None if the handler itself failed
            result = _SERIATIM_OUTCOMES.get(status, "internal_error")
            self.log.emit(
                # a load balancer polls health, and the gateway status, so DEBUG (REQ-22;
                # HL9; TD-slice-4a Q12), unless it broke
                level="ERROR" if result == "internal_error" else "DEBUG",
                request_id=scope[_RID_KEY],
                method="GET",
                **where,
                **fields,
                outcome=result,
                status=status,
                slot_end="none",
                **_NO_GATE,
                bytes_in=0,
                bytes_out=sent.count,
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # lifespan (and anything else) goes to Starlette
            await self._router(scope, receive, send)
            return
        # One count per request, whatever ends it (TD-slice-4d §2.3): the status is the one
        # of a response start that `send` took, which the log line's may not be.
        counted = {"kind": "unclassified", "status": "none"}
        from seriatim_node.observe import Record  # it imports this module

        record = scope[RECORD_KEY] = Record(self.results)

        async def observed(message: MutableMapping[str, Any]) -> None:
            await send(message)
            if message["type"] == "http.response.start":
                # A code over 599 is read as a 5xx (RFC 9110 §15); no other label exists.
                counted["status"] = f"{min(message['status'] // 100, 5)}xx"

        try:
            await self._request(scope, receive, observed, counted)
        finally:
            self.metrics.inc("requests_total", **counted)
            if counted["kind"] == Kind.GATED.value:
                status = counted["status"]
                self.metrics.inc("model_requests_total", model=record.model, status=status)
            record.kind = counted["kind"]
            record.close()

    def _peer_allowed(self, scope: Scope) -> bool:
        """REQ-15a: with `allowed_peers` set, only loopback and the listed addresses. The
        peer is the socket's (uvicorn's proxy headers are off), and an unknown one is
        refused."""
        allowed = self.settings.allowed_peers
        if allowed is None:
            return True
        client = scope.get("client")
        peer = None if client is None else peer_address(client[0])
        return peer is not None and (peer.is_loopback or str(peer) in allowed)

    async def _request(
        self, scope: Scope, receive: Receive, send: Send, counted: dict[str, str]
    ) -> None:
        rid = request_id_from(scope["headers"])
        method = scope["method"]
        if not self._peer_allowed(scope):  # first: before auth, and the body is never read
            self.log.event("peer_refused", level="WARNING", request_id=rid)
            await self.reply(
                send,
                ErrorCode.PEER_NOT_ALLOWED,
                "this address is not allowed",
                request_id=rid,
                method=method,
                outcome="forbidden",
                extra_headers=[(b"connection", b"close")],
            )
            return
        if scope["http_version"] != "1.1":
            await self.reply(
                send,
                ErrorCode.HTTP_VERSION_UNSUPPORTED,
                "only HTTP/1.1 is supported",
                request_id=rid,
                method=method,
                extra_headers=[(b"connection", b"close")],
            )
            return
        names = {k for k, _ in scope["headers"]}
        if b"transfer-encoding" in names and b"content-length" in names:
            # h11 accepts this framing and uses Transfer-Encoding alone (RFC 9112 §6.3), so the
            # sidecar refuses it and closes the connection itself, as §6.1 requires (H28).
            await self.reply(
                send,
                ErrorCode.BAD_REQUEST_BODY,
                "Transfer-Encoding and Content-Length together",
                request_id=rid,
                method=method,
                extra_headers=[(b"connection", b"close")],
            )
            return
        raw_path = scope.get("raw_path")
        if raw_path is None:  # uvicorn with h11 always sets it: fail closed
            await self.reply(
                send,
                ErrorCode.INTERNAL,
                "internal error",
                request_id=rid,
                method=method,
                log_level="ERROR",
                outcome="internal_error",
            )
            return
        try:
            check_raw_path(raw_path)
        except PathError as e:
            await self.reply(send, ErrorCode.BAD_PATH, str(e), request_id=rid, method=method)
            return
        route = classify(method, raw_path)
        counted["kind"] = route.kind.value
        where: _Where = {
            "path": raw_path.decode("latin-1"),
            "kind": route.kind.value,
            "scope": route.scope.value,
            "known": route.known,
        }
        # Auth (TD-slice-2 §3 step 6): before every route-specific answer, the body, the gate.
        decision = authorise(route, scope["headers"], self.keyring)
        if decision.verdict is not Verdict.ALLOW:
            await self.refuse_auth(
                send,
                decision,
                request_id=rid,
                method=method,
                headers=scope["headers"],
                where=where,
            )
            return
        scope[PRINCIPAL_KEY] = decision.principal
        where["client"] = client_of(scope)
        where["model"] = None  # the proxy builds its own line, with the body's model
        if route.kind is not Kind.SERIATIM:
            assert self.proxy is not None  # set by the lifespan
            await self.proxy(scope, receive, send, route, rid)
        elif route.seriatim_status == 404:
            await self.reply(
                send, ErrorCode.NOT_FOUND, "no such path", request_id=rid, method=method, **where
            )
        elif route.seriatim_status == 405:
            allow = ", ".join(sorted(SERIATIM_ROUTES[raw_path].methods)).encode()
            await self.reply(
                send,
                ErrorCode.METHOD_NOT_ALLOWED,
                "method not allowed",
                request_id=rid,
                method=method,
                extra_headers=[(b"allow", allow)],
                **where,
            )
        elif raw_path in _SWITCH_PATHS:
            await self._switch(scope, receive, send, where, rid, raw_path == _OFFLINE_PATH)
        else:
            scope[_RID_KEY] = rid
            await self._seriatim_route(scope, receive, send, where)

    def _admin_state(self) -> state.AdminState:
        admin = self.admin
        assert admin is not None  # set at construction or by the lifespan
        return admin.state

    def _admin_light(self) -> Light:
        admin = self.admin
        assert admin is not None  # likewise
        return admin.light()

    async def _switch(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        where: _Where,
        rid: str,
        going_offline: bool,
    ) -> None:
        """`POST /seriatim/admin/offline` or `/online` (REQ-19a; TD-slice-4c §2.6). The body
        is read before the admin lock is taken, so a slow client never holds it: at most
        the smaller of `SWITCH_BODY_LIMIT` and `max_body_bytes` (413) within the body timeout
        (408). Its refusals are
        `rejected` lines at `INFO`, a failed state write `internal_error` at `ERROR`, and a 200 an
        `ok` line at `INFO` (the committed change has its own `WARNING`, §2.2). The 200's
        `reason` and `changed_by` are redacted as status's are (§2.4)."""
        from seriatim_node import status as status_doc  # it imports this module
        from seriatim_node.proxy import (
            BodyTimeout,
            BodyTooLarge,
            ClientGone,
            declared_length,
            read_body,
        )

        method = scope["method"]
        headers = scope["headers"]
        length = declared_length(headers)
        received = 0
        # Both caps apply: the switch's own and the node's configured REQ-20 limit.
        limit = min(SWITCH_BODY_LIMIT, self.settings.max_body_bytes)

        async def counted() -> MutableMapping[str, Any]:
            nonlocal received
            msg = await receive()
            received += len(msg.get("body", b""))
            return msg

        try:
            if length is not None and length > limit:
                raise BodyTooLarge
            body = await read_body(counted, limit=limit, timeout_s=self.settings.body_timeout_s)
        except anyio.get_cancelled_exc_class():  # e.g. a shutdown while the body arrives
            self._cancelled(rid, method, where, received)
            raise
        except BodyTooLarge:
            await self.reply(
                send,
                ErrorCode.BODY_TOO_LARGE,
                "the request body is too large",
                request_id=rid,
                method=method,
                extra_headers=[(b"connection", b"close")],
                bytes_in=received,
                **where,
            )
            return
        except BodyTimeout:
            await self.reply(
                send,
                ErrorCode.REQUEST_BODY_TIMEOUT,
                "the request body did not arrive in time",
                request_id=rid,
                method=method,
                extra_headers=[(b"connection", b"close")],
                bytes_in=received,
                **where,
            )
            return
        except ClientGone:  # no answer can reach it; one line, as the proxy writes one
            self.log.emit(
                level="INFO",
                request_id=rid,
                method=method,
                **where,
                outcome="client_disconnect",
                status=None,
                slot_end="none",
                **_NO_GATE,
                bytes_in=received,
                bytes_out=0,
            )
            return
        problem, reason = _switch_body(body, going_offline=going_offline)
        if problem is not None:
            await self.reply(
                send,
                ErrorCode.BAD_REQUEST_BODY,
                problem,
                request_id=rid,
                method=method,
                bytes_in=len(body),
                **where,
            )
            return
        admin = self.admin
        assert admin is not None  # set at construction or by the lifespan
        principal = scope.get(PRINCIPAL_KEY)
        key_id = None if principal is None else principal.id
        try:
            if going_offline:
                result = await admin.set_offline(reason, key_id)
            else:
                result = await admin.set_online(key_id)
        except anyio.get_cancelled_exc_class():
            # The switch finishes its write and publish before re-raising a cancellation
            # (§2.2), so the change may be committed: it still gets its one line (#237 F2).
            self._cancelled(rid, method, where, len(body))
            raise
        if result.error is not None:
            await self.reply(
                send,
                ErrorCode.INTERNAL,
                # Read with no await since the call returned, so it is this call's flag.
                switch_error(result, persisted=admin.persisted),
                request_id=rid,
                method=method,
                log_level="ERROR",
                outcome="internal_error",
                bytes_in=len(body),
                **where,
            )
            return
        full = self.keyring is None if principal is None else status_doc.full_view(principal)
        doc = status_doc.admin_doc(result.state, full=full, light=result.light)
        if not going_offline:
            try:
                doc.update(await self._online_gpu())
            except anyio.get_cancelled_exc_class():  # committed: still its one line
                self._cancelled(rid, method, where, len(body))
                raise
        payload = json.dumps(doc, separators=(",", ":")).encode()
        response_headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode()),
            (b"x-seriatim-gate", b"ungated"),
            (b"x-seriatim-node", self.settings.id.encode()),
            (b"x-request-id", rid.encode()),
        ]
        sent = SentBytes(send)
        fields: dict[str, object] = {}
        cancelling = False
        try:
            await _send_response(sent, 200, response_headers, payload)
        except Exception as exc:  # only a write can raise: the client is gone (S1-10)
            note_write_failed(fields, type(exc).__name__)
        except anyio.get_cancelled_exc_class() as exc:  # the write never finished (L2, #237 F7)
            note_write_failed(fields, type(exc).__name__)
            cancelling = True
            raise
        finally:
            try:
                self.log.emit(
                    level="INFO",
                    request_id=rid,
                    method=method,
                    **where,
                    **fields,
                    outcome="ok",
                    status=200,
                    slot_end="none",
                    **_NO_GATE,
                    bytes_in=len(body),
                    bytes_out=sent.count,
                )
            except Exception:  # a line that can't be written never replaces a cancellation
                if not cancelling:
                    raise

    async def _online_gpu(self) -> dict[str, object]:
        """`online`'s `gpu` (and `gpu_error`), from a measurement started after the commit
        point, or after a no-op was decided (TD-slice-4c §2.5, #134): the commit is not
        delayed, only the 200 waits for the probe. Logs a `WARNING` for each device whose
        other programs use above `other_use_warn_share` of its memory; health is unchanged."""
        from seriatim_node import capacity as cap  # it imports this module

        sampler = self.capacity
        assert sampler is not None  # set at construction or by the lifespan
        try:
            gpu, error = cap.gpu_view(await sampler.fresh())
        except Exception as exc:  # the change has committed: it still gets its 200 and line
            gpu, error = None, cap.probe_failed(exc)
        share = self.settings.other_use_warn_share
        for d in cap.over_share(gpu, share):
            try:
                self.log.event(
                    "gpu_other_use",
                    level="WARNING",
                    index=d["index"],
                    other_used_bytes=d["other_used_bytes"],
                    total_bytes=d["total_bytes"],
                    share=share,
                )
            except Exception:  # committed: a line that can't be written never costs the 200
                continue
        if error is not None:
            return {"gpu": None, "gpu_error": error}
        return {"gpu": gpu}

    def _cancelled(self, rid: str, method: str, where: _Where, bytes_in: int) -> None:
        """A switch request's one line when its task is cancelled (TD-slice-4c §2.6). Its
        callers re-raise the cancellation next, so a line that can't be written (a closed
        stdout) is dropped rather than replace the cancellation (#301 F3)."""
        try:
            self.log.emit(
                level="INFO",
                request_id=rid,
                method=method,
                **where,
                outcome="cancelled",
                status=None,
                slot_end="none",
                **_NO_GATE,
                bytes_in=bytes_in,
                bytes_out=0,
            )
        except Exception:  # the cancellation, not the write's error, ends the task
            return

    async def _probe(self) -> str | None:
        """None if Ollama answers well; otherwise the health reason (TD §3.4)."""
        client = self.health_client
        assert client is not None  # set by the lifespan, which runs before any request
        try:
            with anyio.fail_after(self.settings.health_probe_timeout_s):  # total, not per read
                resp = await client.get("/api/version")
        except (httpx.TransportError, TimeoutError):  # every httpx timeout is a TransportError
            return "ollama_unreachable"
        if resp.status_code != 200:
            return "ollama_bad_response"
        try:
            doc = json.loads(resp.content)
        except (ValueError, RecursionError):  # a body that isn't UTF-8; nested too deep (#209)
            return "ollama_bad_response"
        if not isinstance(doc, dict):
            return "ollama_bad_response"
        version = doc.get("version")
        if not isinstance(version, str) or not version:
            return "ollama_bad_response"
        return None

    async def _health(self, request: Request) -> Response:
        gate = self.gate
        assert gate is not None  # set at construction or by the lifespan
        rid = request.scope[_RID_KEY]
        reasons = []
        probe = await self._probe()
        if probe is not None:
            reasons.append(probe)
        if gate.overdue():
            reasons.append("slot_overdue")
        if gate.any_stuck():
            reasons.append("slot_stuck")
        if gate.starting():
            reasons.append("starting")
        exposure = self.exposure
        assert exposure is not None  # set at construction or by the lifespan
        exposed = exposure.health_reason()  # REQ-18's order: after `starting`
        if exposed is not None:
            reasons.append(exposed)
        admin = self.admin
        assert admin is not None  # likewise
        offline = admin.offline
        if offline:  # last in REQ-18's order; health never shows the reason text
            reasons.append("offline_admin")
        doc: dict[str, object] = {"status": "ok"}
        status = 200
        if reasons:
            doc = {"status": "offline" if offline else "degraded", "reasons": reasons}
            status = 503
        request.scope[_STATUS_KEY] = status  # logged by `_seriatim_route`, after the send
        return Response(
            json.dumps(doc, separators=(",", ":")).encode(),
            status_code=status,
            media_type="application/json",
            headers={
                "x-seriatim-gate": "ungated",
                "x-seriatim-node": self.settings.id,
                "x-request-id": rid,
            },
        )

    async def _status(self, request: Request) -> Response:
        """`GET /seriatim/status` (TD-slice-4a §2.3; REQ-17): Ollama's `/api/version` and
        `/api/ps`, read at once through `status_client` under one deadline, and at the same
        time the capacity report (TD-slice-4b §2.5), so status waits for the longer of the
        two, never their sum; then the gate's slots and the exposure state. Once authorised it
        answers 200 whatever Ollama or the probe does: a failure is in the document. `full`
        follows the key the dispatcher left (REQ-5, Q11); capacity is never redacted."""
        from seriatim_node import status as st  # it imports this module, through exposure.py

        gate, exposure, client = self.gate, self.exposure, self.status_client
        sampler = self.capacity
        assert gate is not None and exposure is not None and client is not None  # the lifespan
        assert sampler is not None  # likewise
        reads: list[tuple[st.Read, st.Read]] = []
        capacity: list[dict[str, object]] = []

        from seriatim_node.admin import UNLOADING_MODELS, Light

        admin = self.admin
        assert admin is not None  # as `_admin_light`
        marks: list[object | None] = []

        def take_mark() -> None:
            marks.append(admin.red_mark())  # the red, if any, as `/api/ps` is read (#316 F1)

        async def read() -> None:
            timeout_s = self.settings.health_probe_timeout_s
            reads.append(await st.read_ollama(client, timeout_s, before_ps=take_mark))

        async def measure() -> None:
            capacity.append(await sampler.get())

        async with anyio.create_task_group() as tg:
            tg.start_soon(read)
            tg.start_soon(measure)
        (version_read, ps_read), report = reads[0], capacity[0]
        models, _ = st.loaded_models(*ps_read)
        if models and marks[0] is not None:  # a listing means the read began, so did its mark
            admin.saw_models(marks[0])  # yellow until the re-check confirms (TD-slice-4c §2.3)
        light = self._admin_light()
        if models and light.light == "red":
            # A red reached while the read was out: the list may predate it, so this answer
            # is yellow, and the unloader's red stands (#316 self-review 1).
            light = Light("yellow", UNLOADING_MODELS, None)
        # Fail closed: with keys, a request left no principal is redacted. Only test mode, which
        # has no keyring, gives None the full view.
        principal = request.scope.get(PRINCIPAL_KEY)
        full = self.keyring is None if principal is None else st.full_view(principal)
        starting = gate.starting()
        slots = gate.slots()
        doc = st.build_status(
            node=self.settings.id,
            starting=starting,
            slots=slots,
            now=gate.now(),  # after the slots, so `elapsed_s` is never negative
            version_read=version_read,
            ps_read=ps_read,
            exposure=exposure.current(),
            full=full,
            capacity=report,
            admin=self._admin_state(),
            light=light,
        )
        response = JSONResponse(
            doc,
            headers={
                "x-seriatim-gate": "ungated",
                "x-seriatim-node": self.settings.id,
                "x-request-id": request.scope[_RID_KEY],
            },
        )
        request.scope[_STATUS_KEY] = 200  # logged by `_seriatim_route`, after the send
        return response


_OFFLINE_PATH = b"/seriatim/admin/offline"
_SWITCH_PATHS = frozenset({_OFFLINE_PATH, b"/seriatim/admin/online"})
SWITCH_BODY_LIMIT = 4096  # the switch's body cap, a constant (TD-slice-4c §6)


class _RepeatedKey(ValueError):
    pass


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise _RepeatedKey
    return doc


# A failed switch call's public 500 message (TD-slice-4c §2.1, #237 F12): what happened and
# what the caller must do, without the OS error, which may name a path and goes to the log.
SWITCH_MEMORY_ONLY = (
    "offline took effect in memory only and was not persisted: put the state directory "
    "right, then re-send offline before any restart; see the node's log"
)
SWITCH_NOT_DURABLE = (
    "the change took effect but may not survive a power loss; re-sending the same call is "
    "safe; see the node's log"
)
SWITCH_NOT_WRITTEN = (
    "the admin state could not be written and the node stays as it was; see the node's log"
)
SWITCH_SAVED_UNCERTAIN = (
    "the change was not applied and the node stays as it was, but the saved state may not "
    "match it, so a restart may not keep it: put the state directory right, then re-send "
    "online or offline, whichever the node should be, before any restart; see the node's log"
)


def switch_error(result: Result, *, persisted: bool) -> str:
    """The 500's message for a failed switch write. A missing directory keeps
    `NO_DIRECTORY`'s install instruction, even when a failed write's cause follows it.
    `persisted` is the switch's flag read straight after the call (#237 F15): a change
    not applied while it is False leaves a saved state that may differ from the live one,
    as an `online` refused after the rename does (the file may say online)."""
    if result.error is not None and result.error.startswith(state.NO_DIRECTORY):
        return state.NO_DIRECTORY
    if result.changed and result.state.revision == 0:
        # Only an `offline` held in memory only is published at revision 0, in a new epoch
        # (#243 F9): every written change is the previous revision plus one, at least 1.
        return SWITCH_MEMORY_ONLY
    if result.changed:
        return SWITCH_NOT_DURABLE
    return SWITCH_NOT_WRITTEN if persisted else SWITCH_SAVED_UNCERTAIN


def _switch_body(body: bytes, *, going_offline: bool) -> tuple[str | None, str | None]:
    """`(problem, reason)` for a switch body (TD-slice-4c §2.6; REQ-19a): `problem` is the
    400's message, or None. `online` takes no body at all. `offline` takes none, or a JSON
    object whose only key is `reason`, a string REQ-19a's rule accepts, or null."""
    if not body:
        return None, None
    if not going_offline:
        return "online takes no request body", None
    try:
        doc = json.loads(body.decode("utf-8"), object_pairs_hook=_no_repeats)
    except _RepeatedKey:  # as the state file refuses one (TD-slice-4c §2.1)
        return "the request body repeats a key", None
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "the request body is not valid JSON", None
    if not isinstance(doc, dict):
        return "the request body is not a JSON object", None
    if set(doc) - {"reason"}:  # the key itself is not echoed: it is the caller's text
        return "the request body has a key other than reason", None
    reason = doc.get("reason")
    problem = state.reason_problem(reason)
    if problem is not None:
        return problem, None
    return None, reason


WARN_EVERY_S = 3600.0  # test mode's warning, every hour (REQ-15; TD-slice-2 Q14)


def create_app(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
    gate: Gate | None = None,
    warn_every_s: float = WARN_EVERY_S,
    exposure: ExposureMonitor | None = None,
    capacity: CapacitySampler | None = None,
    admin: AdminSwitch | None = None,
) -> ASGIApp:
    """The sidecar's ASGI app (TD §2.4). Tests may inject the shared ungated `client`, the
    `gate`, the `exposure` monitor (TD-slice-4a §2.3) and the `capacity` sampler (TD-slice-4b
    §2.5); otherwise the lifespan creates them (a new gate starts in its startup quarantine,
    the real monitor checks the node, and the real sampler measures it).
    `warn_every_s` is how often test mode's `WARNING` line repeats: an argument for tests, not
    a setting, so a deployment can't change it (TD-slice-2 §2.4).

    It also quiets the HTTP client's own loggers (L3): httpx logs each request's URL, query
    included, at INFO, and httpcore's DEBUG traces carry Ollama's response headers. Nothing
    configures `logging` in the sidecar, so neither is written as shipped; this keeps it so
    if a handler is ever added."""
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    # Fail closed (TD-slice-2 §2.4): `load_settings` never builds these, but `Settings` can be
    # built directly, and the app must never serve them. The exposure fixture replaces the real
    # check, so it is test mode's alone (TD-slice-4a Q14).
    if not settings.keys and not settings.allow_unauthenticated:
        raise ConfigError(NO_KEYS)
    if settings.exposure_fixture is not None and not settings.allow_unauthenticated:
        raise ConfigError(FIXTURE_NEEDS_ALLOW)
    if settings.probe_fixture is not None and not settings.allow_unauthenticated:
        raise ConfigError(PROBE_FIXTURE_NEEDS_ALLOW)  # likewise (TD-slice-4b Q1)
    check_capacity(settings)  # the service's name and the visible devices (TD-slice-4b §2.6)
    return _Dispatcher(settings, gate, client, warn_every_s, exposure, capacity, admin)


# Libraries whose own log records can carry a secret (a query string, a `Set-Cookie`).
_QUIET_LOGGERS = ("httpx", "httpcore")


class SingletonError(Exception):
    """The singleton lock is held by another sidecar, or cannot be taken (REQ-12b; exit 3)."""


# The open, locked lock file. It is never unlocked, closed or deleted: the OS releases the lock
# when the process exits, for any reason. An int, not a file object, so that nothing (garbage
# collection included) can ever close it behind the code's back (TD §2.4 "Holding the lock").
_SINGLETON_FD: int | None = None


def lock_path(settings: Settings) -> Path:
    """`<lock_dir>/upstream-<port>.lock`: one lock per upstream, since it is always loopback."""
    return settings.lock_dir / f"upstream-{settings.ollama_url.port}.lock"


def _lock(fd: int) -> None:
    """A non-blocking exclusive lock on `fd`: `flock` on POSIX, one byte at offset 0 on
    Windows. Raises `OSError` if it can't be taken."""
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _held(e: OSError) -> bool:
    """Whether a failed lock means another process holds it (not that it can't be taken)."""
    if sys.platform == "win32":
        return e.errno == errno.EACCES
    return isinstance(e, BlockingIOError)


def acquire_singleton(settings: Settings) -> None:
    """Take the host-wide lock for this sidecar's upstream (REQ-12b), or raise
    `SingletonError`. Being unable to take it never lets the sidecar start."""
    global _SINGLETON_FD
    path = lock_path(settings)
    try:
        settings.lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as e:
        raise SingletonError(f"cannot lock {path}: {e.strerror or e}") from None
    try:
        _lock(fd)
    except OSError as e:
        os.close(fd)  # this descriptor holds nothing; the file itself is never removed
        if _held(e):
            raise SingletonError(f"another sidecar holds {path}") from None
        raise SingletonError(f"cannot lock {path}: {e.strerror or e}") from None
    _SINGLETON_FD = fd


USAGE = (
    "usage: seriatim-node [keygen --id <id> --scope infer|control|admin | init-state"
    " | pull --url <sidecar> --model <name> | show-config]"
)


def show_config_command() -> int:
    """`seriatim-node show-config` (TD-slice-5 §6): the resolved settings as JSON, so no script
    re-implements their precedence. The keys are left out whole. Exit 2 for invalid
    configuration. It never takes the lock or starts uvicorn."""
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"seriatim-node: {e}", file=sys.stderr)
        return 2
    # ASCII only: a redirected stdout on Windows can't write every character (the code page).
    print(json.dumps(settings.model_dump(mode="json", exclude={"keys"})))
    return 0


def init_state_command() -> int:
    """`seriatim-node init-state` (SPEC REQ-19a; TD-slice-4c §2.1): a first-install step that
    writes an online state with a new epoch in the state directory. Exit 0 when it is created
    or already valid, 1 when the file is unreadable (never overwritten) or the write failed, 2
    for invalid configuration. It never takes the lock or starts uvicorn."""
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"seriatim-node: {e}", file=sys.stderr)
        return 2
    result = state.init_state(settings.state_dir, test_mode=settings.allow_unauthenticated)
    if result.outcome == "created":
        print(f"seriatim-node: init-state: created {result.detail}")
        return 0
    if result.outcome == "already":
        print(f"seriatim-node: init-state: already initialised, left unchanged: {result.detail}")
        return 0
    if result.outcome == "unreadable":
        print(
            f"seriatim-node: init-state: the state file is unreadable and was not overwritten:"
            f" {result.detail}",
            file=sys.stderr,
        )
        return 1
    print(f"seriatim-node: init-state: failed: {result.detail}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """`seriatim-node` and `python -m seriatim_node` (TD §2.4; TD-slice-2 §2.4). Returns the
    exit code: 2 for invalid configuration, 3 if the singleton lock can't be taken, else 0 once
    uvicorn has stopped.

    `argv` defaults to `sys.argv[1:]`. With no arguments it serves; `keygen …` prints a new key
    and never loads the settings, takes the lock or starts uvicorn (TD-slice-2 §7); `pull` and
    `show-config` are TD-slice-5's (§7, §6); anything else prints `USAGE` on stderr and returns
    2."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["keygen"]:
        return keygen(args[1:], sys.stdout)
    if args == ["init-state"]:
        return init_state_command()
    if args == ["show-config"]:
        return show_config_command()
    if args[:1] == ["pull"]:
        return pull_command(args[1:], sys.stdout)
    if args:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"seriatim-node: {e}", file=sys.stderr)
        return 2
    try:
        acquire_singleton(settings)
    except SingletonError as e:
        print(f"seriatim-node: {e}", file=sys.stderr)
        return 3
    app = create_app(settings)

    # uvicorn inspects the app's signature to tell an app from a factory, so it is handed a
    # plain 3-argument function, whatever the dispatcher's own signature looks like.
    async def asgi(scope: Scope, receive: Receive, send: Send) -> None:
        await app(scope, receive, send)

    uvicorn.run(
        asgi,
        host=settings.listen_host,
        port=settings.listen_port,
        http="h11",
        proxy_headers=False,  # REQ-15a: a header never names the peer
        workers=1,  # REQ-21: the gate is in-process state
        lifespan="on",
        log_config=None,
        access_log=False,  # its line has the query string; the request log never does (L3)
        server_header=False,
        date_header=True,
    )
    return 0
