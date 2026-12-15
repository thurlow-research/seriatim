"""`status.py` (TD-slice-4a §2.2): `/api/ps` and its fixed errors (ST1), the slots and the
document (ST2), redaction (ST3), and the staged `admin_state` and the contract (ST4). From
TD-slice-4b's S4b-4 the document carries the capacity report it is given, a fixed `none` one
here (Appendix B); CP2 checks the sampler's through the route.

Ollama is an `httpx.MockTransport`, so no socket is opened. The tests without a TD mark
cover what S4a-3's ST5 tests again through the app: the two reads run at the same time under
one deadline. Only those use real time, and they read only `time.perf_counter`; the gate's
clocks are injected everywhere else.
"""

from __future__ import annotations

import calendar
import copy
import gzip
import json
import time
import tracemalloc
from collections.abc import AsyncIterator, Awaitable, Callable

import anyio
import httpx
import jsonschema
import pytest
import yaml
from harness import CONTRACT_PATH, LOOPBACK, TIMING_BOUND_S, exchange_body, timer_slack

import seriatim_node
from seriatim_node.admin import Light
from seriatim_node.auth import Principal
from seriatim_node.capacity import Context, Measured, report, unavailable
from seriatim_node.exposure import Exposure
from seriatim_node.gate import Gate, HolderInfo, Lease, Scope, SlotState, SlotView
from seriatim_node.state import AdminState
from seriatim_node.status import (
    BODY_LIMIT,
    OLLAMA_UNREACHABLE,
    PS_PATH,
    PS_TOO_LARGE,
    PS_UNREADABLE,
    VERSION_PATH,
    Read,
    admin_doc,
    build_status,
    full_view,
    loaded_models,
    ollama_version,
    read,
    read_ollama,
    rfc3339,
    slot_doc,
)

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]
# The switch's published states (TD-slice-4c §2.2): as `init-state` leaves it, and offline.
ONLINE = AdminState(False, None, None, None, "1" * 32, 0)
OFFLINE = AdminState(True, "maintenance", "2026-12-11T01:00:00Z", "ops", "2" * 32, 3)
GREEN = Light("green", None, None)
RED = Light("red", None, "2026-12-11T01:00:20Z")
CHUNK = 64 * 1024
STALL_S = 30.0  # a stalled fake's sleep; the deadline under test cancels it long before
WALL = calendar.timegm((2026, 12, 5, 10, 0, 0)) + 0.123  # 2026-12-05T10:00:00.123Z
CAPTURED = json.loads(exchange_body("ps"))["models"]
VERSION_OK: Read = (httpx.Response(200, json={"version": "0.40.19"}), None)
PS_OK: Read = (httpx.Response(200, content=exchange_body("ps")), None)
DOWN: Read = (None, OLLAMA_UNREACHABLE)
PS_EMPTY: Read = (httpx.Response(200, content=b'{"models": []}'), None)
MEASURED_AT = "2026-12-05T10:00:09.001Z"  # the report's own time, not the request's
NONE_REPORT = report(Measured("none"), Context(), MEASURED_AT)
UNAVAILABLE_REPORT = report(unavailable("capacity probe timed out"), Context(), MEASURED_AT)


def client_of(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=f"http://{LOOPBACK}:11435"
    )


def ps_read(handler: Handler) -> Read:
    """`read` of `/api/ps` through `handler`."""

    async def go() -> Read:
        async with client_of(handler) as client:
            return await read(client, PS_PATH)

    return anyio.run(go)


def answer(status: int = 200, content: bytes = b"", **kw: object) -> Handler:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(status, content=content, **kw)  # type: ignore[arg-type]

    return handler


def encoded(body: bytes, encoding: str) -> Handler:
    """A 200 of `body` streamed under `Content-Encoding: encoding`."""
    return answer(content=Streamed(body), headers={"content-encoding": encoding})  # type: ignore[arg-type]


def raising(exc: Exception) -> Handler:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


class Chunks:
    """A streamed body of `count` chunks of `CHUNK` bytes, counting how many were sent."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.sent = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.count):
            self.sent += 1
            yield b" " * CHUNK


class Streamed:
    """`data` streamed in `CHUNK`-byte pieces. Unlike a `bytes` body, which `httpx.Response`
    decodes as it's built, the fake hands it to `read` exactly as a socket would."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for at in range(0, len(self.data), CHUNK):
            yield self.data[at : at + CHUNK]


def ps_of(read_result: Read) -> tuple[list | None, str | None]:
    return loaded_models(*read_result)


# --- ST1: /api/ps ------------------------------------------------------------------------------


@pytest.mark.td("ST1")
def test_the_captured_ps_response_gives_its_models_unchanged():
    assert CAPTURED  # the capture has a model loaded
    models, error = ps_of(ps_read(answer(content=exchange_body("ps"))))
    assert error is None
    assert models == CAPTURED


@pytest.mark.td("ST1")
def test_an_empty_models_list_is_an_empty_list_with_no_error():
    assert ps_of(ps_read(answer(content=b'{"models": []}'))) == ([], None)


@pytest.mark.td("ST1")
@pytest.mark.parametrize(
    ("handler", "error"),
    [
        (raising(httpx.ConnectError("refused")), OLLAMA_UNREACHABLE),
        (raising(httpx.ConnectTimeout("connect")), OLLAMA_UNREACHABLE),
        (raising(httpx.ReadTimeout("read")), OLLAMA_UNREACHABLE),
        (raising(httpx.PoolTimeout("pool")), OLLAMA_UNREACHABLE),
        (raising(httpx.RemoteProtocolError("truncated")), OLLAMA_UNREACHABLE),
        (answer(500, b'{"error": "boom"}'), "ollama answered 500"),
        (answer(404), "ollama answered 404"),
        (answer(content=b"not json"), PS_UNREADABLE),
        (answer(content=b'{"models": []}'.replace(b"[]", b"[\xff]")), PS_UNREADABLE),
        (answer(content=b""), PS_UNREADABLE),
        (answer(content=b"null"), PS_UNREADABLE),
        (answer(content=b"[]"), PS_UNREADABLE),
        (answer(content=b"{}"), PS_UNREADABLE),
        (answer(content=b'{"models": {}}'), PS_UNREADABLE),
        (answer(content=b'{"models": null}'), PS_UNREADABLE),
        (answer(content=b'{"models": [1]}'), PS_UNREADABLE),
        (answer(content=b'{"models": [{}, []]}'), PS_UNREADABLE),
        (encoded(b"not gzip", "gzip"), PS_UNREADABLE),
        (encoded(b'{"models": []}', "br"), PS_UNREADABLE),
        (answer(content=b'{"models": [{"size": NaN}]}'), PS_UNREADABLE),
        (answer(content=b'{"models": [{"size": Infinity}]}'), PS_UNREADABLE),
        (answer(content=b'{"models": [{"size": -Infinity}]}'), PS_UNREADABLE),
        (answer(content=b'\xef\xbb\xbf{"models": []}'), PS_UNREADABLE),
        (answer(content='{"models": []}'.encode("utf-16")), PS_UNREADABLE),
        (answer(content=b"[" * 100_000 + b"]" * 100_000), PS_UNREADABLE),
        (answer(content=b" " * (BODY_LIMIT + 1)), PS_TOO_LARGE),
    ],
)
def test_each_failure_gives_its_fixed_error_and_never_an_empty_list(handler, error):
    models, got = ps_of(ps_read(handler))
    assert models is None
    assert got == error


@pytest.mark.td("ST1")
def test_a_compressed_body_is_unreadable_and_never_decompressed():
    expanded = b'{"models": []}' + b" " * (64 * BODY_LIMIT)
    wire = gzip.compress(expanded)
    assert len(wire) < CHUNK  # one small chunk on the wire, 64 times the limit decoded
    del expanded
    handler = encoded(wire, "gzip")
    tracemalloc.start()
    try:
        got = ps_read(handler)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert got == (None, PS_UNREADABLE)
    assert peak < BODY_LIMIT  # nothing near the expanded size was allocated


@pytest.mark.td("ST1")
@pytest.mark.parametrize("encoding", ["identity", " Identity "])
def test_an_identity_body_is_read(encoding):
    assert ps_of(ps_read(encoded(b'{"models": []}', encoding))) == ([], None)


@pytest.mark.td("ST1")
def test_the_read_asks_for_an_uncompressed_body():
    seen: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("accept-encoding"))
        return httpx.Response(200, content=b'{"models": []}')

    ps_read(handler)
    assert seen == ["identity"]


@pytest.mark.td("ST1")
def test_the_fixed_error_strings():
    assert OLLAMA_UNREACHABLE == "ollama unreachable"
    assert PS_UNREADABLE == "unreadable /api/ps response"
    assert PS_TOO_LARGE == "/api/ps response too large"
    assert BODY_LIMIT == 1024 * 1024


@pytest.mark.td("ST1")
def test_a_body_of_exactly_the_limit_is_read():
    body = b'{"models": []}'
    body += b" " * (BODY_LIMIT - len(body))
    assert ps_of(ps_read(answer(content=body))) == ([], None)


@pytest.mark.td("ST1")
def test_a_long_body_is_read_up_to_the_limit_and_no_further():
    body = Chunks(4 * BODY_LIMIT // CHUNK)
    assert ps_of(ps_read(answer(content=body))) == (None, PS_TOO_LARGE)  # type: ignore[arg-type]
    assert body.sent == BODY_LIMIT // CHUNK + 1  # the chunk that crossed it, and no more


@pytest.mark.td("ST1")
def test_another_status_is_answered_without_reading_its_body():
    body = Chunks(4 * BODY_LIMIT // CHUNK)
    assert ps_of(ps_read(answer(503, body))) == (None, "ollama answered 503")  # type: ignore[arg-type]
    assert body.sent == 0


@pytest.mark.td("ST1")
def test_a_read_past_the_deadline_is_ollama_unreachable():
    timeout_s = 0.3

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == PS_PATH:
            await anyio.sleep(STALL_S)
        return httpx.Response(200, json={"version": "0.40.19"})

    async def go() -> tuple[Read, Read]:
        async with client_of(handler) as client:
            return await read_ollama(client, timeout_s)

    start = time.perf_counter()
    version, ps = anyio.run(go)
    elapsed = time.perf_counter() - start
    assert timeout_s - timer_slack() <= elapsed < timeout_s + TIMING_BOUND_S
    assert ps_of(ps) == (None, OLLAMA_UNREACHABLE)
    assert ollama_version(version) == "0.40.19"  # the other read keeps its own result


@pytest.mark.td("ST1")
def test_no_response_and_no_error_still_reads_as_unreachable():
    assert loaded_models(None, None) == (None, OLLAMA_UNREACHABLE)


def test_the_two_reads_run_at_the_same_time():
    """Each handler waits until the other has started, so only concurrent reads finish."""
    started = {VERSION_PATH: anyio.Event(), PS_PATH: anyio.Event()}
    other = {VERSION_PATH: PS_PATH, PS_PATH: VERSION_PATH}
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        started[path].set()
        await started[other[path]].wait()
        if path == VERSION_PATH:
            return httpx.Response(200, json={"version": "0.40.19"})
        return httpx.Response(200, content=exchange_body("ps"))

    async def go() -> tuple[Read, Read]:
        async with client_of(handler) as client:
            return await read_ollama(client, STALL_S)

    version, ps = anyio.run(go)
    assert sorted(paths) == sorted([VERSION_PATH, PS_PATH])
    assert ollama_version(version) == "0.40.19"
    assert ps_of(ps) == (CAPTURED, None)


def test_both_reads_stalled_end_at_the_one_deadline():
    timeout_s = 0.3

    async def handler(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(STALL_S)
        raise AssertionError("not reached")

    async def go() -> tuple[Read, Read]:
        async with client_of(handler) as client:
            return await read_ollama(client, timeout_s)

    start = time.perf_counter()
    version, ps = anyio.run(go)
    elapsed = time.perf_counter() - start
    assert timeout_s - timer_slack() <= elapsed < timeout_s + TIMING_BOUND_S
    assert version == DOWN
    assert ps == DOWN


# --- ST2: the slots and the document -----------------------------------------------------------


class Clock:
    """The gate's injected monotonic clock."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


ADMIN = Principal("ops", Scope.ADMIN)
INFER = Principal("client-a", Scope.INFER)


def scenario() -> tuple[Gate, Clock]:
    """Four slots after the quarantine, in the gate's order: held (with its model), draining,
    stuck (its holder kept) and free. The held slot was taken 2.34 s ago, at `WALL`."""
    clock = Clock()
    gate = Gate(slots=4, retry_after_s=1, drain_s=10, max_hold_s=60, clock=clock, wall=lambda: WALL)
    clock.now += 10
    held = gate.try_acquire("/api/chat", "rid-held")
    draining = gate.try_acquire("/api/generate", "rid-draining")
    stuck = gate.try_acquire("/api/embed", "rid-stuck")
    assert isinstance(held, Lease) and isinstance(draining, Lease) and isinstance(stuck, Lease)
    held.set_model("Qwen2.5:0.5B")
    draining.finish(clean=False)
    stuck.stuck()
    clock.now += 2.34
    return gate, clock


def document(
    gate: Gate,
    clock: Clock,
    *,
    full: bool = True,
    version_read: Read = VERSION_OK,
    ps: Read = PS_OK,
    exposure: Exposure = Exposure.LOCAL_ONLY,
    capacity: dict[str, object] = NONE_REPORT,
    admin: AdminState = ONLINE,
    light: Light | None = None,
) -> dict:
    starting = gate.starting()
    slots = gate.slots()
    return build_status(
        node="node-a",
        starting=starting,
        slots=slots,
        now=clock(),
        version_read=version_read,
        ps_read=ps,
        exposure=exposure,
        full=full,
        capacity=capacity,
        admin=admin,
        light=light or (RED if admin.offline else GREEN),
    )


@pytest.mark.td("ST2")
def test_the_slots_with_an_admin_view():
    gate, clock = scenario()
    held, draining, stuck, free = document(gate, clock)["slots"]
    assert held == {
        "state": "held",
        "path": "/api/chat",
        "model": "Qwen2.5:0.5B",  # as sent, not normalised
        "request_id": "rid-held",
        "started_at": "2026-12-05T10:00:00.123Z",
        "elapsed_s": 2.3,
        "drain_remaining_s": None,
    }
    assert draining == {
        "state": "draining",
        "path": None,
        "model": None,
        "request_id": None,
        "started_at": None,
        "elapsed_s": None,
        "drain_remaining_s": 7.7,  # 7.66 rounded up
    }
    assert stuck == {
        "state": "stuck",
        "path": "/api/embed",
        "model": None,  # the proxy never recorded one
        "request_id": "rid-stuck",
        "started_at": "2026-12-05T10:00:00.123Z",
        "elapsed_s": 2.3,
        "drain_remaining_s": None,
    }
    assert free == dict.fromkeys(held, None) | {"state": "free"}


@pytest.mark.td("ST2")
@pytest.mark.parametrize(
    ("remaining", "shown"),
    [(7.0, 7.0), (0.3, 0.3), (0.1 + 0.2, 0.3), (0.31, 0.4), (0.01, 0.1), (9.99, 10.0)],
)
def test_drain_remaining_is_rounded_up_to_a_tenth(remaining, shown):
    view = SlotView(SlotState.DRAINING, None, remaining)
    assert slot_doc(view, 0.0, full=True)["drain_remaining_s"] == shown


@pytest.mark.td("ST2")
@pytest.mark.parametrize(
    ("elapsed", "shown"), [(0.0, 0.0), (0.04, 0.0), (0.06, 0.1), (12.44, 12.4)]
)
def test_elapsed_is_rounded_to_a_tenth_on_the_monotonic_clock(elapsed, shown):
    holder = HolderInfo("/api/chat", "rid", started_mono=500.0, started_wall=WALL)
    view = SlotView(SlotState.HELD, holder, None)
    assert slot_doc(view, 500.0 + elapsed, full=True)["elapsed_s"] == shown


@pytest.mark.td("ST2")
def test_started_at_is_rfc_3339_utc_with_milliseconds():
    assert rfc3339(WALL) == "2026-12-05T10:00:00.123Z"
    assert rfc3339(WALL + 0.0004) == "2026-12-05T10:00:00.123Z"
    assert rfc3339(WALL - 0.123) == "2026-12-05T10:00:00.000Z"
    assert rfc3339(WALL + 0.877) == "2026-12-05T10:00:01.000Z"


@pytest.mark.td("ST2")
def test_the_document_in_the_contracts_order():
    gate, clock = scenario()
    doc = document(gate, clock)
    assert list(doc) == [
        "node",
        "version",
        "starting",
        "admin_state",
        "slots",
        "capacity",
        "loaded_models",
        "ollama",
    ]
    assert doc["node"] == "node-a"
    assert doc["version"] == seriatim_node.__version__
    assert doc["starting"] is False
    assert doc["loaded_models"] == CAPTURED
    assert doc["ollama"] == {"reachable": True, "version": "0.40.19", "exposure": "local_only"}
    assert doc["capacity"] == NONE_REPORT  # as given: its own `measured_at` (TD-slice-4b §2.5)
    assert doc["capacity"]["measured_at"] == MEASURED_AT


@pytest.mark.td("ST2")
def test_starting_follows_the_quarantine():
    clock = Clock()
    gate = Gate(slots=2, retry_after_s=1, drain_s=10, max_hold_s=60, clock=clock, wall=lambda: WALL)
    doc = document(gate, clock)
    assert doc["starting"] is True
    assert [s["state"] for s in doc["slots"]] == ["draining", "draining"]
    assert [s["drain_remaining_s"] for s in doc["slots"]] == [10.0, 10.0]
    clock.now += 10
    doc = document(gate, clock)
    assert doc["starting"] is False
    assert [s["state"] for s in doc["slots"]] == ["free", "free"]


@pytest.mark.td("ST2")
@pytest.mark.parametrize(
    ("version_read", "version"),
    [
        (VERSION_OK, "0.40.19"),
        (DOWN, None),
        ((httpx.Response(200, json={}), None), None),
        ((httpx.Response(500, json={"version": "0.40.19"}), None), None),
        ((httpx.Response(200, content=b"not json"), None), None),
        ((httpx.Response(200, json=["0.40.19"]), None), None),
        ((httpx.Response(200, json={"version": ""}), None), None),
        ((httpx.Response(200, json={"version": 40}), None), None),
    ],
)
def test_ollama_follows_api_version(version_read, version):
    gate, clock = scenario()
    doc = document(gate, clock, version_read=version_read, exposure=Exposure.EXPOSED)
    assert doc["ollama"] == {
        "reachable": version is not None,
        "version": version,
        "exposure": "exposed",
    }


@pytest.mark.td("ST2")
def test_an_ps_error_adds_loaded_models_error_before_ollama():
    gate, clock = scenario()
    doc = document(gate, clock, version_read=DOWN, ps=DOWN, exposure=Exposure.UNVERIFIED)
    assert list(doc)[-3:] == ["loaded_models", "loaded_models_error", "ollama"]
    assert doc["loaded_models"] is None
    assert doc["loaded_models_error"] == OLLAMA_UNREACHABLE
    assert doc["ollama"] == {"reachable": False, "version": None, "exposure": "unverified"}


# --- ST3: redaction ----------------------------------------------------------------------------


def key_paths(doc: object, prefix: str = "") -> set[str]:
    """Every key of `doc`, nested ones as `a.b`; a list's items share their parent's prefix."""
    if isinstance(doc, dict):
        out = set()
        for k, v in doc.items():
            out.add(prefix + k)
            if k != "loaded_models":  # Ollama's own document, the same for every key
                out |= key_paths(v, prefix + k + ".")
        return out
    if isinstance(doc, list):
        return set().union(*(key_paths(item, prefix) for item in doc))
    return set()


@pytest.mark.td("ST3")
def test_an_infer_key_sees_the_holders_redacted():
    gate, clock = scenario()
    full = document(gate, clock, full=full_view(ADMIN))
    redacted = document(gate, clock, full=full_view(INFER))
    for shown, hidden in zip(full["slots"], redacted["slots"], strict=True):
        assert {k: hidden[k] for k in ("path", "model", "request_id")} == dict.fromkeys(
            ("path", "model", "request_id")
        )
        for k in ("state", "started_at", "elapsed_s", "drain_remaining_s"):
            assert hidden[k] == shown[k]
    assert [s["path"] for s in full["slots"]] == ["/api/chat", None, "/api/embed", None]
    assert {k: v for k, v in redacted.items() if k != "slots"} == {
        k: v for k, v in full.items() if k != "slots"
    }


@pytest.mark.td("AS22")
def test_a_control_key_sees_the_infer_view():
    """TD-slice-4c §2.4 (#131): a `control` key gets status's redacted view, holders' `path`,
    `model` and `request_id` null, exactly as an `infer` key does."""
    gate, clock = scenario()
    assert full_view(Principal("hand", Scope.CONTROL)) is False
    redacted = document(gate, clock, full=full_view(INFER))
    control = document(gate, clock, full=full_view(Principal("hand", Scope.CONTROL)))
    assert control == redacted
    assert [s["path"] for s in control["slots"]] == [None, None, None, None]


@pytest.mark.td("ST3")
def test_both_views_have_the_same_keys():
    gate, clock = scenario()
    full = document(gate, clock, full=True)
    redacted = document(gate, clock, full=False)
    assert key_paths(full) == key_paths(redacted)
    assert "slots.request_id" in key_paths(redacted)
    for shown, hidden in zip(full["slots"], redacted["slots"], strict=True):
        assert list(shown) == list(hidden)


@pytest.mark.td("ST3")
def test_admin_and_unauthenticated_test_mode_see_everything():
    assert full_view(ADMIN) is True
    assert full_view(None) is True  # test mode: the dispatcher leaves no principal (Q11)
    assert full_view(INFER) is False
    gate, clock = scenario()
    held = document(gate, clock, full=full_view(None))["slots"][0]
    assert (held["path"], held["model"], held["request_id"]) == (
        "/api/chat",
        "Qwen2.5:0.5B",
        "rid-held",
    )


# --- ST4: the staged `admin_state`, the capacity given, and the contract ------------------------


@pytest.fixture(scope="module")
def node_status():
    contract = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    components = contract["components"]
    return jsonschema.Draft202012Validator(
        {**components["schemas"]["NodeStatus"], "components": components},
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )


@pytest.mark.td("ST4")
@pytest.mark.parametrize(
    "capacity",
    [
        NONE_REPORT,
        UNAVAILABLE_REPORT,
        report(Measured("none"), Context(2048, "q8_0", True), MEASURED_AT),
    ],
)
def test_the_capacity_is_the_report_given_for_every_key(capacity):
    """TD-slice-4b §2.5: the sampler's report, unchanged and unredacted for any key (S4b-R16),
    and a copy at the top level, so replacing a field in a document never reaches the
    sampler's cache (`devices` is shared; nothing changes it)."""
    gate, clock = scenario()
    kept = copy.deepcopy(capacity)
    for full in (True, False):
        doc = document(gate, clock, full=full, capacity=capacity)
        assert doc["capacity"] == kept
        doc["capacity"]["source"] = "changed"
    assert capacity == kept


@pytest.mark.td("ST4")
@pytest.mark.td("AS32")
def test_the_admin_state_is_the_switchs_and_redacted_for_infer_and_control():
    """ST4, as S4c-2c changes it: `admin_state` is the switch's published state, not S4a's
    staged one. AS32's document half: `reason` and `changed_by` are shown only when `full`,
    and null otherwise (for an `infer` or a `control` key); the rest is shown to every key."""
    gate, clock = scenario()
    shown = {
        "offline": True,
        "reason": "maintenance",
        "since": "2026-12-11T01:00:00Z",
        "changed_by": "ops",
        "epoch": OFFLINE.epoch,
        "revision": 3,
        "light": "red",
        "light_reason": None,
        "cleared_at": RED.cleared_at,
    }
    # Red stands beside an empty list only (#314).
    assert document(gate, clock, full=True, admin=OFFLINE, ps=PS_EMPTY)["admin_state"] == shown
    redacted = shown | {"reason": None, "changed_by": None}
    offline = document(gate, clock, full=False, admin=OFFLINE, ps=PS_EMPTY)
    assert offline["admin_state"] == redacted
    assert admin_doc(OFFLINE, full=False, light=RED) == redacted
    online = document(gate, clock, full=True)["admin_state"]
    assert online == {
        "offline": False,
        "reason": None,
        "since": None,
        "changed_by": None,
        "epoch": ONLINE.epoch,
        "revision": 0,
        "light": "green",
        "light_reason": None,
        "cleared_at": None,
    }


@pytest.mark.td("AS23")
@pytest.mark.td("AS32")
def test_the_light_and_its_reason_are_shown_to_every_key():
    """The light, its reason and `cleared_at` are never redacted (TD-slice-4c §2.3): the
    reason of a failed unload is the hand-over signal a `control` key waits on."""
    failed = Light("yellow", "unload failed: GET /api/ps: HTTP 500", None)
    doc = admin_doc(OFFLINE, full=False, light=failed)
    assert (doc["light"], doc["light_reason"], doc["cleared_at"]) == (
        "yellow",
        "unload failed: GET /api/ps: HTTP 500",
        None,
    )


@pytest.mark.td("AS26")
def test_red_never_stands_beside_a_model_the_same_status_read_lists():
    """#314: between red and the next re-check a local client can load a model. Status reads
    `/api/ps` itself, so a nonempty list turns its light yellow `unloading models`, as the
    re-check will; an empty list keeps red, and a failed read (no list) can't contradict it.
    The other lights are never changed by the list."""
    gate, clock = scenario()
    listed = document(gate, clock, admin=OFFLINE, light=RED)
    assert listed["loaded_models"]
    shown = listed["admin_state"]
    assert (shown["light"], shown["light_reason"], shown["cleared_at"]) == (
        "yellow",
        "unloading models",
        None,
    )
    empty = document(gate, clock, admin=OFFLINE, light=RED, ps=PS_EMPTY)
    assert empty["admin_state"]["light"] == "red"
    down = document(gate, clock, admin=OFFLINE, light=RED, ps=DOWN)
    assert (down["loaded_models"], down["admin_state"]["light"]) == (None, "red")
    failed = Light("yellow", "unload failed: GET /api/ps: HTTP 500", None)
    for light in (GREEN, failed):
        doc = document(gate, clock, admin=OFFLINE, light=light)
        assert (doc["admin_state"]["light"], doc["admin_state"]["light_reason"]) == (
            light.light,
            light.reason,
        )


def every_document() -> list[dict]:
    """The documents of ST1 to ST3, in both views, Ollama down included."""
    ps_reads = [
        ps_read(answer(content=exchange_body("ps"))),
        ps_read(answer(content=b'{"models": []}')),
        ps_read(raising(httpx.ConnectError("refused"))),
        ps_read(answer(500)),
        ps_read(answer(content=b'{"models": [1]}')),
        ps_read(answer(content=b" " * (BODY_LIMIT + 1))),
    ]
    version_reads = [VERSION_OK, DOWN, (httpx.Response(200, json={}), None)]
    docs = []
    for full in (True, False):
        gate, clock = scenario()
        for ps in ps_reads:
            for version_read in version_reads:
                for exposure in Exposure:
                    docs.append(
                        document(
                            gate,
                            clock,
                            full=full,
                            version_read=version_read,
                            ps=ps,
                            exposure=exposure,
                        )
                    )
        clock = Clock()
        starting = Gate(slots=1, retry_after_s=1, drain_s=10, max_hold_s=60, clock=clock)
        docs.append(document(starting, clock, full=full, version_read=DOWN, ps=DOWN))
        docs.append(document(starting, clock, full=full, capacity=UNAVAILABLE_REPORT))
    return docs


@pytest.mark.td("ST4")
def test_every_document_validates_against_node_status(node_status):
    docs = every_document()
    assert len(docs) == 2 * (6 * 3 * 3 + 2)
    assert any(d["loaded_models"] is None and not d["ollama"]["reachable"] for d in docs)
    for doc in docs:
        node_status.validate(doc)


@pytest.mark.td("ST4")
def test_the_validator_checks_capacitys_branches_and_formats(node_status):
    """The validation above is not vacuous: `Capacity`'s `unavailable` branch, the required
    properties and the date-time format are all enforced."""
    gate, clock = scenario()
    good = document(gate, clock, capacity=UNAVAILABLE_REPORT)  # a `none` report has no `error`
    node_status.validate(good)
    broken = []
    for change in (
        lambda d: d["capacity"].pop("error"),  # `unavailable` requires `error`
        lambda d: d["capacity"].update(usable_bytes=1),  # and a null `usable_bytes`
        lambda d: d["capacity"].update(measured_at="yesterday"),
        lambda d: d["slots"][0].update(started_at="10:00"),
        lambda d: d["admin_state"].update(epoch="0" * 31),
        lambda d: d.pop("loaded_models"),
    ):
        doc = copy.deepcopy(good)
        change(doc)
        broken.append(doc)
    for doc in broken:
        with pytest.raises(jsonschema.ValidationError):
            node_status.validate(doc)
