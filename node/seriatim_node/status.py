"""The status document of `GET /seriatim/status` (TD-slice-4a §2.2; SPEC REQ-17, REQ-5).

- `read` and `read_ollama`: Ollama's `/api/version` and `/api/ps`, read at the same time under
  one deadline, each body read up to `BODY_LIMIT` and no further (Q13);
- `ollama_version` and `loaded_models`: what those reads mean, with `/api/ps`'s errors as
  fixed strings, never an empty list in place of an error;
- `slot_doc`: one slot, every `Slot` property present, the holder's `path`, `model` and
  `request_id` null unless `full` (REQ-5);
- `staged_capacity` and `STAGED_ADMIN_STATE`: the placeholders S4b and S4c replace;
- `build_status`: the document, in the contract's order (`NodeStatus`).

Everything but the two reads is pure. S4a-2 adds the module; nothing calls it until S4a-3
adds the route, its client and the wiring in `app.py`, which imports this module inside
`create_app`, as it imports `exposure.py` (this module imports `exposure.py`, which imports
`app.py`).
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

import anyio
import httpx

import seriatim_node
from seriatim_node.auth import Principal
from seriatim_node.exposure import Exposure
from seriatim_node.gate import Scope, SlotView

VERSION_PATH = "/api/version"
PS_PATH = "/api/ps"
BODY_LIMIT = 1 << 20  # 1 MiB: a longer body is an error, and is never read past this
IDENTITY = {"Accept-Encoding": "identity"}  # Ollama on loopback has no need to compress

ZERO_EPOCH = "0" * 32
# The state REQ-19a gives a node just after `init-state`, until S4c's durable switch.
STAGED_ADMIN_STATE: Mapping[str, object] = MappingProxyType(
    {
        "offline": False,
        "reason": None,
        "since": None,
        "changed_by": None,
        "epoch": ZERO_EPOCH,
        "revision": 0,
    }
)
CAPACITY_NOT_BUILT = "capacity probe not built"

# `/api/ps`'s fixed error strings (§2.2). `read` builds the last two from the path it read.
OLLAMA_UNREACHABLE = "ollama unreachable"
PS_UNREADABLE = f"unreadable {PS_PATH} response"
PS_TOO_LARGE = f"{PS_PATH} response too large"

Read = tuple[httpx.Response | None, str | None]  # the response, or None and why


def answered(status: int) -> str:
    """The error for a status other than 200."""
    return f"ollama answered {status}"


def rfc3339(wall: float) -> str:
    """A wall-clock time in RFC 3339 UTC with milliseconds, as the log's `ts`."""
    ms = round(wall * 1000)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000))
    return f"{stamp}.{ms % 1000:03d}Z"


# --- Reading Ollama ----------------------------------------------------------------------------


async def read(client: httpx.AsyncClient, path: str, limit: int = BODY_LIMIT) -> Read:
    """One `GET`, asking for the body uncompressed. A 200's body is read up to `limit` bytes
    and no further; any other status is returned with no body read. A 200 with a
    `Content-Encoding` other than `identity` is unreadable, its body unread: decoding it could
    expand one small chunk past `limit` before the cap is checked. Every transport failure, an
    httpx timeout included, is `ollama unreachable`. The caller bounds the whole read
    (`read_ollama`)."""
    try:
        async with client.stream("GET", path, headers=IDENTITY) as resp:
            if resp.status_code != 200:
                return httpx.Response(resp.status_code), None
            if resp.headers.get("content-encoding", "identity").strip().lower() != "identity":
                return None, f"unreadable {path} response"
            body = bytearray()
            async for chunk in resp.aiter_bytes():  # identity: the bytes as sent, undecoded
                body += chunk
                if len(body) > limit:
                    return None, f"{path} response too large"
    except httpx.TransportError:
        return None, OLLAMA_UNREACHABLE
    return httpx.Response(200, content=bytes(body)), None


async def read_ollama(client: httpx.AsyncClient, timeout_s: float) -> tuple[Read, Read]:
    """`/api/version` and `/api/ps` at the same time, both under one deadline started at the
    same instant (Q13). A read that hasn't finished by then, the wait for a connection
    included, is `ollama unreachable`; the other keeps its own result."""
    reads: dict[str, Read] = {
        VERSION_PATH: (None, OLLAMA_UNREACHABLE),
        PS_PATH: (None, OLLAMA_UNREACHABLE),
    }

    async def one(path: str) -> None:
        reads[path] = await read(client, path)

    with anyio.move_on_after(timeout_s):
        async with anyio.create_task_group() as tg:
            tg.start_soon(one, VERSION_PATH)
            tg.start_soon(one, PS_PATH)
    return reads[VERSION_PATH], reads[PS_PATH]


def _refuse_constant(name: str) -> object:
    raise ValueError(f"{name} is not standard JSON")


def _finite_float(text: str) -> float:
    """A JSON number with a fraction or an exponent, refused if it overflows to an infinity:
    `1e999` is valid JSON, but `float` reads it as `inf`, which `parse_constant` never sees."""
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} overflows a float")
    return value


def _json(resp: httpx.Response) -> object:
    """The body as JSON, or None for one that isn't standard UTF-8 JSON (`null` reads as None
    too). As `num_ctx.parse_body`: UTF-8 only, a BOM refused, and so are nesting too deep to
    parse and `NaN` and the infinities, which the route's `JSONResponse` couldn't serialize,
    whether written as constants or as numbers that overflow a float (`1e999`, `-1e999`).
    Integers of any size are kept: they serialize."""
    try:
        text = resp.content.decode("utf-8")
        doc: object = json.loads(text, parse_constant=_refuse_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):  # not UTF-8, a BOM, a constant, not JSON, too deep
        return None
    return doc


def ollama_version(version_read: Read) -> str | None:
    """Ollama's version, or None when it isn't reachable: health's rule (TD-slice-1 §3.4), a
    200 whose body is a JSON object with a non-empty string `version`."""
    resp, _ = version_read
    if resp is None or resp.status_code != 200:
        return None
    doc = _json(resp)
    if not isinstance(doc, dict):
        return None
    version = doc.get("version")
    if not isinstance(version, str) or not version:
        return None
    return version


def loaded_models(
    resp: httpx.Response | None, error: str | None
) -> tuple[list[Any] | None, str | None]:
    """`/api/ps`'s `models`, unchanged as JSON values, and no error; otherwise None and the
    fixed error string. Never an empty list in place of an error (REQ-17)."""
    if resp is None:
        return None, error or OLLAMA_UNREACHABLE
    if resp.status_code != 200:
        return None, answered(resp.status_code)
    doc = _json(resp)
    if not isinstance(doc, dict):
        return None, PS_UNREADABLE
    models = doc.get("models")
    if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
        return None, PS_UNREADABLE
    return models, None


# --- The document ------------------------------------------------------------------------------


def full_view(principal: Principal | None) -> bool:
    """True for an `admin` key, and in unauthenticated test mode, where the dispatcher leaves
    no principal (Q11). False for an `infer` key (REQ-5)."""
    return principal is None or principal.scope is Scope.ADMIN


def staged_capacity(measured_at: str) -> dict[str, object]:
    """`Capacity`'s `unavailable` branch, until S4b's probes (REQ-16)."""
    return {
        "source": "unavailable",
        "usable_bytes": None,
        "basis": None,
        "devices": [],
        "default_num_ctx": None,
        "kv_cache_type": None,
        "flash_attention": None,
        "measured_at": measured_at,
        "error": CAPACITY_NOT_BUILT,
    }


def _round_up(seconds: float) -> float:
    """Up to the next 0.1 s. The 1e-9 keeps a float such as 0.1 + 0.2 (0.30000000000000004)
    from rounding up a whole step."""
    return math.ceil(seconds * 10 - 1e-9) / 10


def slot_doc(view: SlotView, now: float, *, full: bool) -> dict[str, object]:
    """One `Slot`, every property present whatever the key, so the shape never depends on it.
    `now` is the gate's monotonic clock, read after `view`."""
    holder = view.holder
    shown = holder if full else None
    return {
        "state": view.state.value,
        "path": shown.path if shown else None,
        "model": shown.model if shown else None,
        "request_id": shown.request_id if shown else None,
        "started_at": rfc3339(holder.started_wall) if holder else None,
        "elapsed_s": round(now - holder.started_mono, 1) if holder else None,
        "drain_remaining_s": (
            _round_up(view.drain_remaining_s) if view.drain_remaining_s is not None else None
        ),
    }


def build_status(
    *,
    node: str,
    starting: bool,
    slots: Sequence[SlotView],
    now: float,
    wall: float,
    version_read: Read,
    ps_read: Read,
    exposure: Exposure,
    full: bool,
) -> dict[str, object]:
    """The `NodeStatus` document, in the contract's order. `slots` and `starting` come from the
    gate, `now` from its monotonic clock after them, `wall` is the request's time, and the
    reads from `read_ollama`."""
    models, error = loaded_models(*ps_read)
    version = ollama_version(version_read)
    doc: dict[str, object] = {
        "node": node,
        "version": seriatim_node.__version__,
        "starting": starting,
        "admin_state": dict(STAGED_ADMIN_STATE),
        "slots": [slot_doc(v, now, full=full) for v in slots],
        "capacity": staged_capacity(rfc3339(wall)),
        "loaded_models": models,
    }
    if error is not None:
        doc["loaded_models_error"] = error
    doc["ollama"] = {
        "reachable": version is not None,
        "version": version,
        "exposure": exposure.value,
    }
    return doc
