"""`gate.py` (TD-slice-1 §2.2, §3.1, §3.2): the gate (G1 to G12) and the path rules (K1 to K6)."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from seriatim_node.gate import (
    GATED_ADMIN,
    GATED_INFER,
    UNGATED_ADMIN,
    UNGATED_INFER,
    Busy,
    Gate,
    HolderInfo,
    Kind,
    Lease,
    PathError,
    Route,
    Scope,
    SlotState,
    SlotView,
    Starting,
    check_raw_path,
    classify,
)


class Clock:
    """An injectable clock, advanced by hand."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def make(
    slots: int = 1,
    retry_after_s: int = 15,
    drain_s: float = 5.0,
    max_hold_s: float = 600.0,
    *,
    ready: bool = True,
) -> tuple[Gate, Clock, Clock]:
    clock, wall = Clock(1000.0), Clock(1_700_000_000.0)
    gate = Gate(slots, retry_after_s, drain_s, max_hold_s, clock=clock, wall=wall)
    if ready:
        clock.advance(drain_s)
    return gate, clock, wall


def lease(gate: Gate, path: str = "/api/chat", rid: str = "r") -> Lease:
    got = gate.try_acquire(path, rid)
    assert isinstance(got, Lease), got
    return got


def states(gate: Gate) -> list[SlotState]:
    return [v.state for v in gate.slots()]


@pytest.mark.td("G1")
def test_g1_after_the_quarantine_a_lease_holds_the_slot():
    gate, clock, wall = make()
    got = lease(gate, "/api/generate", "req-1")
    assert states(gate) == [SlotState.HELD]
    assert got.info == HolderInfo("/api/generate", "req-1", clock.t, wall.t)
    assert got.deadline == clock.t + 600.0


@pytest.mark.td("G2")
def test_g2_one_slot_held_gives_busy_with_retry_after():
    gate, clock, _ = make()
    lease(gate)
    clock.advance(2.5)
    got = gate.try_acquire("/api/chat", "r2")
    assert got == Busy(retry_after_s=15, busy_for_s=2.5)


@pytest.mark.td("G3")
def test_g3_two_slots_two_leases_then_busy():
    gate, _, _ = make(slots=2)
    a, b = lease(gate, rid="a"), lease(gate, rid="b")
    assert a.info.request_id == "a" and b.info.request_id == "b"
    assert states(gate) == [SlotState.HELD, SlotState.HELD]
    assert isinstance(gate.try_acquire("/api/chat", "c"), Busy)


@pytest.mark.td("G4")
def test_g4_clean_finish_frees_at_once():
    gate, _, _ = make()
    assert lease(gate).finish(clean=True) is True
    assert states(gate) == [SlotState.FREE]
    lease(gate)


@pytest.mark.td("AS23")
@pytest.mark.td("AS27")
@pytest.mark.td("AS28")
def test_quiet_is_false_while_held_draining_or_starting_but_not_stuck():
    """`Gate.quiet()` (TD-slice-4c §2.3): the unloader's wait. A stuck slot never blocks it;
    a drain expires as `slots()` expires it."""
    gate, clock, _ = make(slots=2, drain_s=5.0, ready=False)
    assert gate.quiet() is False  # the startup quarantine
    clock.advance(5.0)
    assert gate.quiet() is True
    held = lease(gate)
    assert gate.quiet() is False
    held.finish(clean=False)
    assert gate.quiet() is False  # draining
    clock.advance(5.0)
    assert gate.quiet() is True
    lease(gate, rid="r2").stuck()
    assert gate.quiet() is True


@pytest.mark.td("G4")
def test_g4_unclean_finish_drains_for_drain_s():
    gate, clock, _ = make(retry_after_s=1, drain_s=5.0)
    assert lease(gate).finish(clean=False) is True
    assert states(gate) == [SlotState.DRAINING]
    clock.advance(1.5)
    got = gate.try_acquire("/api/chat", "r2")
    assert got == Busy(retry_after_s=math.ceil(3.5), busy_for_s=0.0)
    clock.advance(3.25)
    assert gate.try_acquire("/api/chat", "r3") == Busy(retry_after_s=1, busy_for_s=0.0)
    clock.advance(0.25)  # exactly drain_s after the finish: drain_until <= now
    lease(gate, rid="r4")


@pytest.mark.td("G4")
def test_g4_retry_after_is_never_below_the_configured_value():
    gate, clock, _ = make(retry_after_s=15, drain_s=5.0)
    lease(gate).finish(clean=False)
    assert gate.try_acquire("/api/chat", "r").retry_after_s == 15


@pytest.mark.td("G5")
def test_g5_finish_is_idempotent_and_never_frees_a_newer_lease():
    gate, _, _ = make()
    old = lease(gate, rid="old")
    assert old.finish(clean=True) is True
    new = lease(gate, rid="new")
    assert old.finish(clean=True) is False
    assert old.finish(clean=False) is False
    assert old.stuck() is False
    view = gate.slots()[0]
    assert view.state is SlotState.HELD and view.holder == new.info
    assert isinstance(gate.try_acquire("/api/chat", "x"), Busy)


@pytest.mark.td("G5")
def test_g5_stuck_then_finish_stays_stuck():
    gate, clock, _ = make()
    held = lease(gate)
    assert held.stuck() is True
    assert held.stuck() is False
    assert held.finish(clean=True) is False
    assert held.finish(clean=False) is False
    clock.advance(10_000)
    assert states(gate) == [SlotState.STUCK]
    assert isinstance(gate.try_acquire("/api/chat", "x"), Busy)


@pytest.mark.td("G6")
def test_g6_slots_show_state_holder_and_drain():
    gate, clock, _ = make(slots=4, drain_s=5.0)
    held, drained, stuck = lease(gate, rid="h"), lease(gate, rid="d"), lease(gate, rid="s")
    assert held.info.model is None  # until the proxy has read the body (TD-slice-3 §2.3)
    held.set_model("Qwen2.5:0.5B")  # raw, as the request gave it
    stuck.set_model("m")
    drained.finish(clean=False)
    stuck.stuck()
    clock.advance(2.0)
    assert gate.slots() == [
        SlotView(SlotState.HELD, held.info, None),
        SlotView(SlotState.DRAINING, None, 3.0),
        SlotView(SlotState.STUCK, stuck.info, None),
        SlotView(SlotState.FREE, None, None),
    ]
    assert [view.holder.model if view.holder else None for view in gate.slots()] == [
        "Qwen2.5:0.5B", None, "m", None,
    ]  # fmt: skip
    assert held.info == HolderInfo("/api/chat", "h", clock.t - 2.0, 1_700_000_000.0, "Qwen2.5:0.5B")


@pytest.mark.td("G6")
def test_g6_set_model_after_the_end_leaves_a_newer_holder_alone():
    """TD-slice-3 §2.3: an ended lease's `set_model` never touches the slot, which may hold a
    newer lease by then."""
    gate, _, _ = make()
    old = lease(gate, rid="old")
    old.set_model("first")
    assert gate.slots()[0].holder == old.info and old.info.model == "first"
    old.finish(clean=True)
    new = lease(gate, rid="new")
    old.set_model("late")
    assert old.info.model == "late"
    assert gate.slots()[0].holder == new.info and new.info.model is None


@pytest.mark.td("G6")
def test_g6_overdue_after_max_hold_plus_grace_and_any_stuck():
    gate, clock, _ = make(slots=3, max_hold_s=100.0)
    held = lease(gate, rid="h")
    lease(gate, rid="s").stuck()
    lease(gate, rid="d").finish(clean=False)
    clock.advance(129.0)
    assert gate.overdue() == []
    clock.advance(2.0)
    assert gate.overdue() == [held.info]  # default grace 30 s; the stuck holder never counts
    assert gate.overdue(grace_s=100.0) == []
    assert gate.any_stuck() is True


@pytest.mark.td("G6")
def test_g6_any_stuck_is_false_without_a_stuck_slot():
    gate, _, _ = make(slots=2)
    lease(gate).finish(clean=False)
    lease(gate)
    assert gate.any_stuck() is False


@pytest.mark.td("G7")
def test_g7_a_thousand_concurrent_callers_one_lease():
    gate, _, _ = make(slots=1)

    async def caller(i: int) -> Lease | Busy | Starting:
        await asyncio.sleep(0)
        return gate.try_acquire("/api/chat", f"r{i}")

    async def main() -> list[Lease | Busy | Starting]:
        return await asyncio.gather(*(caller(i) for i in range(1000)))

    results = asyncio.run(main())
    assert sum(isinstance(r, Lease) for r in results) == 1
    assert sum(isinstance(r, Busy) for r in results) == 999


@pytest.mark.td("G8")
def test_g8_starting_retry_never_exceeds_drain_s():
    # At this reading `(t + 600) - t` comes out a hair over 600 (600.0000000000018).
    clock = Clock(15845.03494819458)
    gate = Gate(1, 1, 600, 600.0, clock=clock, wall=Clock(0.0))
    assert gate.try_acquire("/api/chat", "r") == Starting(retry_after_s=600)


@pytest.mark.td("G8")
def test_g8_startup_quarantine():
    gate, clock, _ = make(slots=2, drain_s=5.0, ready=False)
    assert gate.starting() is True
    assert gate.try_acquire("/api/chat", "r") == Starting(retry_after_s=5)
    assert states(gate) == [SlotState.DRAINING, SlotState.DRAINING]
    clock.advance(1.25)
    assert gate.try_acquire("/api/chat", "r") == Starting(retry_after_s=4)
    assert gate.starting() is True
    clock.advance(3.75)
    assert gate.starting() is False
    assert states(gate) == [SlotState.FREE, SlotState.FREE]
    lease(gate)


@pytest.mark.td("G8")
def test_g8_fractional_drain_is_capped_at_its_ceiling():
    # Verifies the round-up of a fractional remainder (1.25 -> 2); it passes with the cap
    # removed. The cap itself is verified by the 600 s case above.
    clock = Clock(15845.03494819458)
    gate = Gate(1, 1, 1.25, 600.0, clock=clock, wall=Clock(0.0))
    assert gate.try_acquire("/api/chat", "r") == Starting(retry_after_s=2)


@pytest.mark.td("G8")
def test_g8_fractional_drain_rounds_up():
    gate, clock, _ = make(drain_s=2.5, ready=False)
    assert gate.try_acquire("/api/chat", "r") == Starting(retry_after_s=3)
    clock.advance(1.5)
    assert gate.try_acquire("/api/chat", "r") == Starting(retry_after_s=1)


OPS = st.lists(
    st.one_of(
        st.just(("acquire",)),
        st.tuples(st.just("finish"), st.booleans(), st.integers(0, 7)),
        st.tuples(st.just("stuck"), st.integers(0, 7)),
        st.tuples(st.just("tick"), st.floats(0, 8, allow_nan=False)),
    ),
    max_size=60,
)


@pytest.mark.td("G9")
@settings(max_examples=300, deadline=None)
@given(n=st.integers(1, 4), ops=OPS)
def test_g9_property_the_limit_holds(n, ops):
    gate, clock, _ = make(slots=n, drain_s=3.0, ready=False)
    leases: list[Lease] = []
    for op in ops:
        if op[0] == "acquire":
            before = states(gate)
            got = gate.try_acquire("/api/chat", "r")
            if isinstance(got, Lease):
                assert SlotState.FREE in before
                leases.append(got)
            elif isinstance(got, Busy):
                assert SlotState.FREE not in before
                assert got.retry_after_s >= 15
        elif op[0] == "finish" and leases:
            leases[op[2] % len(leases)].finish(clean=op[1])
        elif op[0] == "stuck" and leases:
            leases[op[1] % len(leases)].stuck()
        elif op[0] == "tick":
            clock.advance(op[1])
        s = states(gate)
        assert len(s) == n
        busy = sum(x in (SlotState.HELD, SlotState.DRAINING, SlotState.STUCK) for x in s)
        assert busy <= n
        assert s.count(SlotState.HELD) == sum(
            1 for v in gate.slots() if v.state is SlotState.HELD and v.holder is not None
        )


@pytest.mark.td("G10")
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"slots": 0}, "slots must be at least 1"),
        ({"slots": -1}, "slots must be at least 1"),
        ({"slots": float("nan")}, "slots must be at least 1"),
        ({"drain_s": 0}, "drain_s must be greater than 0"),
        ({"drain_s": -1.0}, "drain_s must be greater than 0"),
        ({"drain_s": float("nan")}, "drain_s must be greater than 0"),
        ({"max_hold_s": 0}, "max_hold_s must be greater than 0"),
        ({"max_hold_s": float("nan")}, "max_hold_s must be greater than 0"),
        ({"retry_after_s": 0}, "retry_after_s must be at least 1"),
        ({"retry_after_s": float("nan")}, "retry_after_s must be at least 1"),
    ],
)
def test_g10_invalid_gate_settings_raise(kwargs, message):
    args = {"slots": 1, "retry_after_s": 15, "drain_s": 5.0, "max_hold_s": 600.0} | kwargs
    with pytest.raises(ValueError) as e:
        Gate(**args)
    assert str(e.value) == message


@pytest.mark.td("G10")
def test_g10_the_smallest_valid_settings_are_accepted():
    gate = Gate(slots=1, retry_after_s=1, drain_s=0.001, max_hold_s=0.001)
    assert len(gate.slots()) == 1


@pytest.mark.td("G11")
@pytest.mark.parametrize("jump", [86_400.0, -86_400.0])
def test_g11_wall_clock_moves_change_nothing(jump):
    gate, clock, wall = make(slots=2, retry_after_s=1, drain_s=5.0, max_hold_s=100.0)
    held = lease(gate, rid="h")
    lease(gate, rid="d").finish(clean=False)
    clock.advance(1.0)
    before = (gate.try_acquire("/api/chat", "x"), gate.slots(), gate.overdue())
    wall.advance(jump)
    assert (gate.try_acquire("/api/chat", "x"), gate.slots(), gate.overdue()) == before
    assert before[0] == Busy(retry_after_s=4, busy_for_s=1.0)
    assert held.info.started_wall == 1_700_000_000.0


@pytest.mark.td("G11")
def test_g11_the_overdue_boundary_is_strict():
    clock = Clock(0.0)
    gate = Gate(1, 15, 4.0, 64.0, clock=clock, wall=Clock(0.0))
    clock.advance(4.0)
    held = lease(gate)
    clock.advance(64.0 + 32.0)  # exactly max_hold_s + grace_s (all exact in binary)
    assert gate.overdue(grace_s=32.0) == []
    clock.advance(0.001)
    assert gate.overdue(grace_s=32.0) == [held.info]


@pytest.mark.td("G12")
def test_g12_retry_after_uses_the_earliest_drain():
    gate, clock, _ = make(slots=3, retry_after_s=1, drain_s=10.0)
    held = lease(gate, rid="h")
    a, b = lease(gate, rid="a"), lease(gate, rid="b")
    clock.advance(1.0)
    a.finish(clean=False)  # drains until +11
    clock.advance(5.0)
    b.finish(clean=False)  # drains until +16
    clock.advance(1.0)  # now +7: 4 s and 9 s left
    assert [v.drain_remaining_s for v in gate.slots()] == [None, 4.0, 9.0]
    assert gate.try_acquire("/api/chat", "x") == Busy(retry_after_s=4, busy_for_s=7.0)
    assert held.info.request_id == "h"


@pytest.mark.td("G12")
def test_g12_every_slot_draining_gives_busy_for_zero():
    gate, clock, _ = make(slots=2, retry_after_s=1, drain_s=10.0)
    lease(gate).finish(clean=False)
    clock.advance(3.0)
    lease(gate).finish(clean=False)
    assert gate.try_acquire("/api/chat", "x") == Busy(retry_after_s=7, busy_for_s=0.0)


@pytest.mark.td("G12")
def test_g12_busy_for_is_the_oldest_holder_and_ignores_stuck():
    gate, clock, _ = make(slots=3, retry_after_s=2)
    lease(gate, rid="s").stuck()
    clock.advance(1.0)
    lease(gate, rid="old")
    clock.advance(2.0)
    lease(gate, rid="new")
    clock.advance(3.0)
    assert gate.try_acquire("/api/chat", "x") == Busy(retry_after_s=2, busy_for_s=5.0)


# --- Path safety and classification (K1 to K6) ---------------------------------------------

# Resolved from this file, so the same path works when mutmut copies tests/ into node/.
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HEX64 = "0123456789abcdef" * 4
BLOB = b"/api/blobs/sha256:" + HEX64.encode()

UI = Route(Kind.UNGATED, Scope.INFER, True, None)
UA = Route(Kind.UNGATED, Scope.ADMIN, True, None)
GI = Route(Kind.GATED, Scope.INFER, True, None)
GA = Route(Kind.GATED, Scope.ADMIN, True, None)
UNKNOWN = Route(Kind.GATED, Scope.ADMIN, False, None)

K1_KNOWN = [
    ("GET", b"/", UI),
    ("HEAD", b"/", UI),
    ("GET", b"/api/tags", UI),
    ("GET", b"/api/ps", UI),
    ("GET", b"/api/version", UI),
    ("POST", b"/api/show", UI),
    ("GET", b"/v1/models", UI),
    ("POST", b"/api/pull", UA),
    ("POST", b"/api/push", UA),
    ("POST", b"/api/copy", UA),
    ("DELETE", b"/api/delete", UA),
    ("HEAD", BLOB, UA),
    ("POST", BLOB, UA),
    ("POST", b"/api/generate", GI),
    ("POST", b"/api/chat", GI),
    ("POST", b"/api/embed", GI),
    ("POST", b"/api/embeddings", GI),
    ("POST", b"/v1/chat/completions", GI),
    ("POST", b"/v1/completions", GI),
    ("POST", b"/v1/embeddings", GI),
    ("POST", b"/api/create", GA),
]
K1_UNKNOWN = [
    ("OPTIONS", b"/api/tags"),
    ("GET", b"/api/chat"),
    ("POST", b"/api/chat/"),
    ("POST", b"/API/CHAT"),
    ("post", b"/api/chat"),
    ("PUT", b"/api/chat"),
    ("POST", b"/api/blobs"),
    ("POST", b"/api/blobs/sha256:XYZ"),
    ("GET", b"/api/unknown"),
    ("POST", b"/api/new-feature"),
]


@pytest.mark.td("K1")
@pytest.mark.parametrize(("method", "path", "route"), K1_KNOWN)
def test_k1_listed_pairs(method, path, route):
    assert classify(method, path) == route


@pytest.mark.td("K1")
@pytest.mark.parametrize(("method", "path"), K1_UNKNOWN)
def test_k1_unlisted_pairs_are_gated_admin_unknown(method, path):
    assert classify(method, path) == UNKNOWN


@pytest.mark.td("K1")
@pytest.mark.parametrize(
    ("method", "path", "scope", "status", "known"),
    [
        ("GET", b"/seriatim/health", Scope.NONE, 200, True),
        # TD-slice-2 §2.3 (S2-R3): every other `/seriatim/*` pair needs `admin`
        ("POST", b"/seriatim/health", Scope.ADMIN, 405, False),
        ("HEAD", b"/seriatim/health", Scope.ADMIN, 405, False),
        ("GET", b"/seriatim/nope", Scope.ADMIN, 404, False),
        ("GET", b"/seriatim", Scope.ADMIN, 404, False),
        ("GET", b"/seriatim/", Scope.ADMIN, 404, False),
    ],
)
def test_k1_seriatim_paths(method, path, scope, status, known):
    assert classify(method, path) == Route(Kind.SERIATIM, scope, known, status)


START = "the path must start with /"
DOUBLE = "the path contains //"
BACKSLASH = "the path contains a backslash"
CONTROL = "the path contains a control byte"
DOTS = "the path contains a . or .. segment"

K2_REFUSED = [
    (b"/api/chat/../show", DOTS),
    (b"/api/./chat", DOTS),
    (b"/api//chat", DOUBLE),
    (b"/api/%2e%2e/show", "the path contains %2e"),
    (b"/api/%2E%2e/show", "the path contains %2e"),
    (b"/api%2fchat", "the path contains %2f"),
    (b"/api%2Fchat", "the path contains %2f"),
    (b"/api%5cchat", "the path contains %5c"),
    (b"/api%5Cchat", "the path contains %5c"),
    (b"/api\\chat", BACKSLASH),
    (b"/api/chat%00", "the path contains %00"),
    (b"/api/chat\x01", CONTROL),
    (b"api/chat", START),
    (b"//api/chat", DOUBLE),
    (b"", START),
    (b"/..", DOTS),
    (b"/.", DOTS),
    (b"/api/..", DOTS),
]


@pytest.mark.td("K2")
@pytest.mark.parametrize(("path", "message"), K2_REFUSED)
def test_k2_unsafe_paths_raise(path, message):
    with pytest.raises(PathError) as e:
        check_raw_path(path)
    assert str(e.value) == message


@pytest.mark.td("K2")
@pytest.mark.parametrize(
    "path", [BLOB, b"/api/show%20x", b"/", b"/api/chat", b"/a.b/..c/.d", b"/api/%41"]
)
def test_k2_safe_paths_pass(path):
    assert check_raw_path(path) is None


_SAFE_SEGMENT = st.text(alphabet="abcxyz019-_~:", min_size=1, max_size=6).map(str.encode)
_BAD_SEGMENT = st.sampled_from([b".", b".."])
_BAD_ESCAPE = st.sampled_from([b"%2e", b"%2E", b"%2f", b"%2F", b"%5c", b"%5C", b"%00"])


@pytest.mark.td("K2")
@settings(max_examples=300)
@given(
    before=st.lists(_SAFE_SEGMENT, max_size=4),
    after=st.lists(_SAFE_SEGMENT, max_size=4),
    bad=_BAD_SEGMENT,
)
def test_k2_any_dot_segment_raises(before, after, bad):
    with pytest.raises(PathError):
        check_raw_path(b"/" + b"/".join([*before, bad, *after]))


@pytest.mark.td("K2")
@settings(max_examples=300)
@given(
    head=st.lists(_SAFE_SEGMENT, min_size=1, max_size=4),
    tail=st.text(alphabet="abc-", max_size=4).map(str.encode),
    escape=_BAD_ESCAPE,
)
def test_k2_any_listed_escape_raises(head, tail, escape):
    with pytest.raises(PathError):
        check_raw_path(b"/" + b"/".join(head) + escape + tail)


def _route_pairs() -> dict[str, set[tuple[str, bytes]]]:
    data = json.loads((FIXTURES / "route-pairs.json").read_text(encoding="utf-8"))
    return {
        cls: {(m, p.encode()) for m, p in data[cls]}
        for cls in ("ungated_infer", "ungated_admin", "gated_infer", "gated_admin")
    }


@pytest.mark.td("K3")
def test_k3_tables_equal_the_route_pairs_fixture():
    pairs = _route_pairs()
    blob = {(m, BLOB) for m in ("HEAD", "POST")}
    assert set(UNGATED_INFER) == pairs["ungated_infer"]
    placeholder = {(m, p) for m, p in pairs["ungated_admin"] if b"<64 hex>" in p}
    assert {m for m, _ in placeholder} == {"HEAD", "POST"}
    assert set(UNGATED_ADMIN) == pairs["ungated_admin"] - placeholder
    assert all(classify(m, p) == UA for m, p in blob)
    assert set(GATED_INFER) == pairs["gated_infer"]
    assert set(GATED_ADMIN) == pairs["gated_admin"]


@pytest.mark.td("K3")
def test_k3_every_pair_exists_in_the_route_probe():
    probe = json.loads((FIXTURES / "ollama-0.40.21.json").read_text(encoding="utf-8"))
    seen = {(r["method"], r["path"]): r["exists"] for r in probe["route_probe"]}
    for cls, pairs in _route_pairs().items():
        for method, path in pairs:
            assert seen.get((method, path.decode())) is True, (cls, method, path)


@pytest.mark.td("K4")
@pytest.mark.parametrize("byte", [*range(0x20), 0x7F])
def test_k4_every_forbidden_byte_raises(byte):
    with pytest.raises(PathError) as e:
        check_raw_path(b"/api/chat" + bytes([byte]))
    assert str(e.value) == CONTROL


@pytest.mark.td("K4")
@pytest.mark.parametrize("byte", [0x20, 0x7E, 0x80, 0xFF])
def test_k4_bytes_outside_the_forbidden_set_pass(byte):
    check_raw_path(b"/api/chat" + bytes([byte]))  # the boundaries of `< 0x20` and `== 0x7f`


@pytest.mark.td("K4")
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", b"/api/chat%41"),
        ("POST", b"/api/chat%252e"),
        ("POST", b"/api/%252e%252e/show"),
        ("POST", b"/api/chat%20"),
        ("GET", b"/api/tags%20"),
    ],
)
def test_k4_allowed_escapes_classify_by_raw_bytes(method, path):
    check_raw_path(path)
    assert classify(method, path) == UNKNOWN


@pytest.mark.td("K5")
@pytest.mark.parametrize("method", ["HEAD", "POST"])
@pytest.mark.parametrize(
    "digest",
    [HEX64[:63], HEX64 + "0", HEX64.upper(), HEX64 + "/"],
    ids=["63-hex", "65-hex", "upper-case", "trailing-slash"],
)
def test_k5_malformed_digests_are_unknown(method, digest):
    path = b"/api/blobs/sha256:" + digest.encode()
    check_raw_path(path)
    assert classify(method, path) == UNKNOWN


@pytest.mark.td("K5")
@pytest.mark.parametrize("method", ["HEAD", "POST"])
def test_k5_trailing_newline_is_refused_and_never_a_blob(method):
    path = BLOB + b"\n"
    with pytest.raises(PathError):
        check_raw_path(path)
    assert classify(method, path) == UNKNOWN  # fullmatch: `$` never matches before a \n


@pytest.mark.td("K5")
@pytest.mark.parametrize("method", ["HEAD", "POST"])
def test_k5_exact_digest_is_ungated_admin(method):
    assert classify(method, BLOB) == UA


@pytest.mark.td("K5")
@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT", "head", "post"])
def test_k5_other_methods_on_a_blob_are_unknown(method):
    assert classify(method, BLOB) == UNKNOWN


@pytest.mark.td("K6")
@pytest.mark.parametrize(
    "path", [b"/seriatimx", b"/seriatim-health", b"/Seriatim/health", b"/SERIATIM/health"]
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_k6_look_alikes_are_forwarded_gated(method, path):
    route = classify(method, path)
    assert route == UNKNOWN
    assert route.kind is not Kind.SERIATIM
