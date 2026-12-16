"""`nvidia.py` (TD-slice-4b §2.2): M1 to M4 (S4b-2a-1), M7 with M2's two-attempt case
(S4b-2a-2), and M5, M6 and M8 (S4b-2b).

Each case of the fixture files is replayed through `ReplayHost` and its whole report
compared with the case's `expected`, written from the raw figures by REQ-16's rules (SPEC
§8.1), the context settings and `measured_at` aside. Every case is derived from the one
NVIDIA recording by the edit it states (Q13). Cases a sanitised fixture can't hold (a
`size_vram` that is a string or a bool, a bracketed `process_name`, a UUID in upper case)
and the deadline's cases, which need a clock, are edits of a fixture case made here.
Unmarked: the inventory failures M13 tests with `failure.json` (S4b-3).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from harness import drop_other_used

from seriatim_node.admin import NO_PROBE_FOUND, gpu_held
from seriatim_node.capacity import (
    TIMED_OUT,
    Context,
    Measured,
    PsRead,
    Ran,
    Recording,
    ReplayHost,
    Tree,
    parse_recording,
    report,
)
from seriatim_node.capture import check_sanitised
from seriatim_node.nvidia import CUT_SLACK_S, Clock, NvidiaSettings, _differ, probe, ps_vram
from seriatim_node.probe_raw import APPS, INVENTORY, Visible, parse_visible

PROBES = Path(__file__).parents[1] / "fixtures" / "probes"
FILES = ("nvidia_a1.json", "nvidia_a2.json", "nvidia_b.json")
CASES: dict[str, Any] = {}
for _file in FILES:
    CASES.update(json.loads((PROBES / _file).read_text(encoding="utf-8"))["cases"])
SOURCE = "capacity-win32-20261209T081404Z-7324.json"
WALL = 1_796_637_600.123
MIB = 1_048_576
CONTEXT_KEYS = ("default_num_ctx", "kv_cache_type", "flash_attention", "measured_at")
SIZE = re.compile(r"-(24|48)g$")

IDS = {
    "M1": (
        "idle",
        "tree-and-another-process-using-memory",
        "another-process-using-memory",
        "free-plus-ollama-above-total",
    ),
    "M2": ("whose-memory-by-tree", "reparented-runner", "model-loads-mid-measurement"),
    "M3": (
        "tree-rows-unknown",
        "size-vram-above-total-minus-free",
        "tree-rows-unknown-ps-failed",
        "tree-rows-mixed",
        "insufficient-permissions",
        "unknown-outside-tree",
    ),
    "M4": (
        "two-devices-largest",
        "two-devices-tie",
        "two-devices-unknown",
        "two-devices-ps-without-tree-memory",
    ),
    "M5": ("apps-exits-non-zero", "apps-times-out", "apps-refused"),
    "M6": (
        "tree-not-readable",
        "service-not-found",
        "service-manager-did-not-answer",
        "service-lookup-not-supported",
        "cross-check-fails-every-attempt",
        "cross-check-fails-then-passes",
    ),
    "M8": (
        "visible-uuid-one-of-two",
        "visible-index-bus-order",
        "hidden-device-process",
        "visible-uuid-matches-nothing",
        "visible-index-past-the-end",
        "visible-mig",
        "visible-empty",
        "visible-minus-one",
    ),
    "M7": (
        "figures-within-1-percent",
        "used-past-1-percent",
        "free-past-1-percent",
        "figures-differ-every-attempt",
        "two-devices-one-differs-every-attempt",
        "device-lists-differ-then-agree",
        "totals-differ-then-agree",
        "device-lists-differ-every-attempt",
        "check-fails-then-agrees",
        "figures-differ-then-check-fails-last",
        "check-fails-then-figures-differ-last",
        "two-devices-check-fails-every-attempt",
        "figures-differ-then-device-lists-differ-last",
        "device-lists-differ-then-figures-differ-last",
        "inventory-exits-after-figures-differ",
        "inventory-times-out",
    ),
}
# A tree PID whose process row has another basename is credited, and named once (Q20).
UNEXPECTED = {f"whose-memory-by-tree-{s}g": ((103, "proc-0"),) for s in (24, 48)}


def shape(name: str) -> str:
    return SIZE.sub("", name)


def td_id(name: str) -> str:
    return next(tid for tid, shapes in IDS.items() if shape(name) in shapes)


class Ticks:
    """A monotonic clock the test moves; `Stepping` moves it by `step` on each attempt call,
    as if each took that long."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class Stepping:
    """A `ReplayHost` whose every attempt call takes `step` seconds of the clock, and which
    keeps each call's argument and timeout."""

    def __init__(self, inner: ReplayHost, ticks: Ticks, step: float) -> None:
        self.inner, self.ticks, self.step = inner, ticks, step
        self.platform = inner.platform
        self.seen: list[tuple[object, float]] = []

    def _took(self, arg: object, timeout_s: float) -> None:
        self.seen.append((arg, timeout_s))
        self.ticks.t += self.step

    def run(self, argv: Sequence[str], timeout_s: float) -> Ran:
        ran = self.inner.run(argv, timeout_s)
        self._took(tuple(argv), timeout_s)
        return ran

    def service_tree(self, service: str, timeout_s: float) -> Tree:
        tree = self.inner.service_tree(service, timeout_s)
        self._took(service, timeout_s)
        return tree

    def api_ps(self, timeout_s: float) -> PsRead:
        read = self.inner.api_ps(timeout_s)
        self._took("api_ps", timeout_s)
        return read

    def __getattr__(self, name: str) -> Any:  # the `once` calls, which no NVIDIA probe makes
        return getattr(self.inner, name)


def recording(name: str) -> Recording:
    return parse_recording(CASES[name]["recorded"])


def path(rec: Recording) -> str:
    """`nvidia-smi`'s path as the case recorded it, as `NvidiaProbe` passes it."""
    found = rec.which["nvidia-smi"]
    assert found is not None
    return found


def settings(rec: Recording) -> NvidiaSettings:
    """The recording's settings, as load parses them (§2.6)."""
    visible = parse_visible(rec.cuda_visible_devices, rec.cuda_device_order)
    return NvidiaSettings(rec.ollama_service, visible)


def measure(
    rec: Recording, *, deadline: float = 1e9, step: float = 1.0
) -> tuple[Measured, ReplayHost, Stepping]:
    """Replays `rec` with its own path, service and visible devices. The wall clock moves
    with the monotonic one, so `Measured.at` shows which call it was read after."""
    replay = ReplayHost(rec)
    ticks = Ticks()
    host = Stepping(replay, ticks, step)
    clock = Clock(ticks, lambda: WALL + ticks.t)
    m = probe(host, path(rec), deadline, settings=settings(rec), clock=clock)
    return m, replay, host


def doc(m: Measured) -> dict[str, object]:
    """The report without its context settings, as a case's `expected` holds it: each
    device's `other_used_bytes` (TD-slice-4c AS30) is checked against its rule here and then
    dropped, since the recorded cases predate it."""
    d = report(m, Context(), "unused")
    return {k: v for k, v in drop_other_used(d).items() if k not in CONTEXT_KEYS}


def with_attempt(rec: Recording, i: int, **calls: Any) -> Recording:
    attempts = list(rec.attempts)
    attempts[i] = replace(attempts[i], **calls)
    return replace(rec, attempts=tuple(attempts))


# --- The fixtures' cases --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", [pytest.param(n, marks=pytest.mark.td(td_id(n)), id=n) for n in CASES]
)
def test_each_case_reports_its_expected_report(name):
    case = CASES[name]
    rec = recording(name)
    m, replay, host = measure(rec)
    assert doc(m) == case["expected"]
    assert replay.attempts_used == case["attempts_used"]
    # Inventory B's wall time: each call takes 1 s, and B is an attempt's fifth.
    assert m.at == (WALL + 5.0 * case["attempts_used"] if m.source == "nvidia-smi" else None)
    assert m.unexpected_names == UNEXPECTED.get(name, ())
    for arg, _ in host.seen:  # the recorded path and service, whatever the platform
        if isinstance(arg, tuple):
            assert arg[0] == rec.which["nvidia-smi"]
        elif arg != "api_ps":
            assert arg == rec.ollama_service


def test_every_case_is_derived_sanitised_trimmed_and_at_two_sizes():
    shapes: dict[str, set[str]] = {}
    for name, case in CASES.items():
        assert check_sanitised(case["recorded"]) == [], name
        assert case["derived"]["from"] == SOURCE and case["derived"]["edit"], name
        assert case["trimmed"] is True
        assert len(case["recorded"]["attempts"]) == case["attempts_used"], name
        sized = SIZE.search(name)
        if sized:
            shapes.setdefault(shape(name), set()).add(sized.group(1))
        else:  # only a report with no memory figure is at one size (Q13)
            assert case["expected"]["source"] in ("unavailable", "none"), name
    assert all(sizes == {"24", "48"} for sizes in shapes.values()), shapes
    assert {s for group in IDS.values() for s in group} == {shape(n) for n in CASES}


# --- M3: `/api/ps`'s figures ----------------------------------------------------------------------


@pytest.mark.td("M3")
@pytest.mark.parametrize(
    "model",
    [
        {"name": "model-0"},
        {"name": "model-0", "size_vram": -1},
        {"name": "model-0", "size_vram": "16762714191"},
        {"name": "model-0", "size_vram": 16762714191.0},
        {"name": "model-0", "size_vram": True},
    ],
    ids=["missing", "negative", "string", "float", "bool"],
)
def test_a_size_vram_that_is_not_a_count_fails_the_read(model):
    for size in (24, 48):
        rec = recording(f"tree-rows-unknown-{size}g")
        m, _, _ = measure(with_attempt(rec, 0, api_ps=([model], None)))
        assert doc(m) == CASES[f"tree-rows-unknown-ps-failed-{size}g"]["expected"]


def test_ps_vram_sums_counts_only():
    assert ps_vram([]) == 0
    assert ps_vram([{"size_vram": 0}, {"size_vram": 7}]) == 7
    assert ps_vram([{"size_vram": 3}, {"size_vram": 7}]) == 10
    assert ps_vram([{"size_vram": 7}, {"size_vram": None}]) is None
    assert ps_vram(["model"]) is None


def test_an_answer_without_models_or_error_is_a_failed_read():
    rec = recording("tree-rows-unknown-24g")
    m, _, _ = measure(with_attempt(rec, 0, api_ps=(None, None)))
    assert doc(m) == CASES["tree-rows-unknown-ps-failed-24g"]["expected"]


# --- The calls ------------------------------------------------------------------------------------


def test_each_call_runs_the_given_path_with_its_query_and_the_time_left():
    rec = recording("idle-24g")
    m, _, host = measure(rec, deadline=4.5, step=1.0)
    assert m.source == "nvidia-smi"
    smi = "C:\\placeholder\\nvidia-smi.exe"
    assert path(rec) == smi
    assert (
        host.seen
        == [
            ((smi, *INVENTORY[1:]), 2.0),  # the smaller of 2 s and what is left
            ((smi, *APPS[1:]), 2.0),
            ("ollama-service", 2.0),
            ("api_ps", 1.5),
            ((smi, *INVENTORY[1:]), 0.5),
        ]
    )


# --- M7: the deadline -----------------------------------------------------------------------------

EVERY = "figures-differ-every-attempt-24g"
U0, F24, T24 = 18629, 5694, 24576


def transition(k: int) -> dict[str, object]:
    """`figures-differ-every-attempt-24g`'s report had attempt k been the last complete one."""
    free, used = (F24 - 1000 - k) * MIB, (U0 + 1000 + k) * MIB
    device = {
        "index": 0,
        "uuid": "GPU-00000000-0000-0000-0000-000000000000",
        "name": "gpu-0",
        "total_bytes": T24 * MIB,
        "used_bytes": used,
        "free_bytes": free,
        "ollama_used_bytes": None,
        "usable_bytes": free,
        "basis": "free_only",
    }
    return {
        "source": "nvidia-smi",
        "usable_bytes": free,
        "basis": "free_only",
        "transition": True,
        "devices": [device],
    }


@pytest.mark.td("M7")
def test_a_deadline_after_two_attempts_lets_the_second_decide():
    m, replay, _ = measure(recording(EVERY), deadline=10.0, step=1.0)  # 5 s per attempt
    assert doc(m) == transition(2)
    assert replay.attempts_used == 2
    assert len(replay.calls) == 10  # the third attempt never started


@pytest.mark.td("M7")
def test_a_deadline_inside_the_first_attempt_is_a_timeout_and_no_further_call():
    m, replay, _ = measure(recording(EVERY), deadline=2.5, step=1.0)
    assert m == Measured("unavailable", error=TIMED_OUT)
    assert replay.calls == ["inventory_a", "apps", "service_tree"]  # /api/ps had nothing left


@pytest.mark.td("M7")
def test_an_inventory_cut_by_the_deadline_is_a_timeout_not_the_tools():
    rec = recording("inventory-times-out")
    m, _, _ = measure(rec, deadline=1.5, step=2.0)  # its timeout was the 1.5 s left
    assert m.error == TIMED_OUT
    m, _, _ = measure(rec, deadline=2.0, step=2.0)  # its own 2 s, though the deadline passed
    assert m.error == "nvidia-smi timed out"
    m, _, _ = measure(rec, deadline=1.5, step=1.5)  # returned at the deadline itself
    assert m.error == TIMED_OUT
    # A run's timeout below 2 s makes its timeout a cut whatever the clock then reads: a
    # host can't time a command out early, and a coarse clock may read short (§2.1).
    m, _, _ = measure(rec, deadline=1.5, step=1.0)
    assert m.error == TIMED_OUT


@pytest.mark.td("M7")
def test_one_percent_is_inside_and_a_mib_more_is_outside():
    # No integer difference sits exactly on 1 % of the fixtures' totals, so the boundary
    # itself is checked at a total of 10000 MiB.
    assert not _differ(100, 0, 10_000) and not _differ(0, 100, 10_000)
    assert _differ(101, 0, 10_000) and _differ(0, 101, 10_000)


CUT = {
    "apps": Ran(None, ""),
    "service_tree": Tree(frozenset(), "service manager did not answer"),
    "api_ps": (None, "ollama unreachable"),
    "inventory_b": Ran(None, ""),
}
AT = {"apps": 6.0, "service_tree": 7.0, "api_ps": 8.0, "inventory_b": 9.0}  # in attempt 2


@pytest.mark.td("M7")
@pytest.mark.parametrize("call", list(CUT))
def test_a_step_cut_in_a_later_attempt_leaves_the_last_complete_one_to_decide(call):
    rec = with_attempt(recording(EVERY), 1, **{call: CUT[call]})
    m, replay, _ = measure(rec, deadline=AT[call] + 1.0, step=1.0)
    assert doc(m) == transition(1)
    assert replay.calls[-1] == call  # no call after the cut


TICK = 0.016  # Python's `time.monotonic` on Windows ticks every ~15.6 ms


@pytest.mark.td("M7")
@pytest.mark.parametrize("call", list(CUT))
def test_a_cut_step_whose_clock_reads_one_tick_short_is_still_cut(call):
    # The step returns at AT + 1 s, one tick before the deadline; its timeout was 1.016 s.
    rec = with_attempt(recording(EVERY), 1, **{call: CUT[call]})
    m, replay, _ = measure(rec, deadline=AT[call] + 1.0 + TICK, step=1.0)
    assert doc(m) == transition(1)
    assert replay.calls[-1] == call  # no call after the cut


@pytest.mark.td("M7")
@pytest.mark.parametrize("call", ["apps", "inventory_b"])
def test_an_overflow_that_runs_out_at_the_deadline_is_malformed_not_a_cut(call):
    # As a cut step would: its timeout was what was left, and it returns at the deadline.
    rec = with_attempt(recording(EVERY), 1, **{call: Ran(None, "", overflow=True)})
    m, _, _ = measure(rec, deadline=AT[call] + 1.0, step=1.0)
    assert m == Measured("unavailable", error="malformed nvidia-smi output")


@pytest.mark.td("M7")
def test_a_transition_keeps_the_trees_warning():
    warning = "cgroup v1: re-parented runners are not found"
    rec = recording(EVERY)
    for i in range(len(rec.attempts)):
        tree = replace(rec.attempts[i].service_tree, warnings=(warning,))
        rec = with_attempt(rec, i, service_tree=tree)
    m, _, _ = measure(rec)
    assert doc(m) == {**transition(4), "warnings": [warning]}


@pytest.mark.td("M5")
def test_a_failure_that_is_no_cut_is_the_steps_own():
    rec = recording(EVERY)
    # The process query ran out its own 2 s: a failed query, so the attempt completes.
    m, replay, _ = measure(with_attempt(rec, 1, apps=CUT["apps"]), step=1.0)
    assert doc(m) == transition(4)
    assert replay.attempts_used == 4
    # A tree error 0.5 s before the deadline: no cut, so `/api/ps` is still read.
    tree = with_attempt(rec, 1, service_tree=CUT["service_tree"])
    m, replay, _ = measure(tree, deadline=AT["service_tree"] + 1.5, step=1.0)
    assert doc(m) == transition(1)
    assert replay.calls[-1] == "api_ps"
    # A refusal is no timeout, whatever its timeout: the tree is still read.
    refused = with_attempt(rec, 1, apps=Ran(None, "", refused=True))
    m, replay, _ = measure(refused, deadline=AT["apps"] + 1.5, step=1.0)
    assert doc(m) == transition(1)
    assert replay.calls[-1] == "service_tree"
    m, _, _ = measure(with_attempt(rec, 1, inventory_b=CUT["inventory_b"]), step=1.0)
    assert m.error == "nvidia-smi timed out"
    m, _, _ = measure(with_attempt(rec, 1, api_ps=CUT["api_ps"]), step=1.0)  # a failed read
    assert doc(m) == transition(4)


# The cut's slack (§2.1): a tree or `/api/ps` error with the clock `CUT_SLACK_S` short of the
# deadline is the deadline's; a millisecond more short, and it is the step's own failure.
SLACK = {"service_tree": "api_ps", "api_ps": "inventory_b"}  # each step, and the call after it


@pytest.mark.td("M7")
@pytest.mark.parametrize("call", list(SLACK))
def test_an_error_exactly_the_slack_short_of_the_deadline_is_a_cut(call):
    rec = with_attempt(recording(EVERY), 1, **{call: CUT[call]})
    deadline = AT[call] + 1.0 + CUT_SLACK_S  # the step returns at AT + 1 s
    assert AT[call] + 1.0 == deadline - CUT_SLACK_S  # exact in binary floating point
    m, replay, _ = measure(rec, deadline=deadline, step=1.0)
    assert doc(m) == transition(1)
    assert replay.calls[-1] == call  # no call after the cut


@pytest.mark.td("M7")
def test_an_error_inside_the_slack_with_its_own_2_s_is_no_cut():
    # The tree starts with exactly 2 s left, so its timeout is its own, and returns inside
    # the slack: no cut, so `/api/ps` still starts. (Dyadic figures: exact in floats.)
    step = 1.96875
    tree = Tree(frozenset(), "service manager did not answer")
    rec = with_attempt(recording(IDLE), 0, service_tree=tree)
    m, replay, host = measure(rec, deadline=2 * step + 2.0, step=step)
    assert host.seen[2] == ("ollama-service", 2.0)
    assert replay.calls[-1] == "api_ps"
    assert m == Measured("unavailable", error=TIMED_OUT)  # inventory B had nothing left


@pytest.mark.td("M7")
@pytest.mark.parametrize("call", list(SLACK))
def test_an_error_a_millisecond_more_short_is_no_cut(call):
    rec = with_attempt(recording(EVERY), 1, **{call: CUT[call]})
    m, replay, _ = measure(rec, deadline=AT[call] + 1.0 + 0.051, step=1.0)
    assert replay.calls[-1] == SLACK[call]  # the next step started: no cut
    # The tree's error leaves `/api/ps` to run into the deadline, so inventory B is cut;
    # `/api/ps`'s failure leaves inventory B, which completes the attempt.
    assert doc(m) == transition(1 if call == "service_tree" else 2)


# --- Inventory and process-query failures (M13's and M5's, S4b-3 and S4b-2b) ---------------------

IDLE = "idle-24g"
ROW = "0, GPU-00000000-0000-0000-0000-000000000000, gpu-0, 24576, 18629, 5694, 00000000:00:00.0\n"


@pytest.mark.parametrize("call", ["inventory_a", "inventory_b"])
@pytest.mark.parametrize(
    ("ran", "error"),
    [
        (Ran(None, "", refused=True), "an abandoned probe command is still running"),
        (Ran(None, ""), "nvidia-smi timed out"),
        (Ran(-9, "", overflow=True), "malformed nvidia-smi output"),
        # An overflowing child that outlived the kill (host.py): overflow, not a timeout.
        (Ran(None, "", overflow=True), "malformed nvidia-smi output"),
        (Ran(0, "0, GPU-x, gpu-0, [N/A], 1, 1, 00000000:00:00.0\n"), "malformed nvidia-smi output"),
        (Ran(0, "\n"), "nvidia-smi listed no devices"),
        (Ran(3, ""), "nvidia-smi exited 3"),
    ],
)
def test_an_inventory_failure_is_fatal(call, ran, error):
    m, _, _ = measure(with_attempt(recording(IDLE), 0, **{call: ran}))
    assert m == Measured("unavailable", error=error)


@pytest.mark.td("M5")
@pytest.mark.parametrize(
    "apps",
    [
        Ran(-9, "", overflow=True),
        Ran(0, "GPU-00000000-0000-0000-0000-000000000000, x, proc-0, 1\n"),
        Ran(0, "GPU-00000000-0000-0000-0000-000000000009, 101, proc-0, 1\n"),
    ],
    ids=["overflow", "malformed", "a device not in inventory A"],
)
def test_a_malformed_process_query_is_fatal(apps):
    m, _, _ = measure(with_attempt(recording(IDLE), 0, apps=apps))
    assert m == Measured("unavailable", error="malformed nvidia-smi output")


@pytest.mark.td("M5")
def test_a_process_query_that_succeeds_empty_is_attribution_with_nothing():
    m, _, _ = measure(recording(IDLE))  # exit 0, no rows
    assert [(d.basis, d.ollama_used_bytes) for d in m.devices] == [("free_plus_ollama", 0)]


@pytest.mark.td("M5")
def test_a_process_query_cut_by_the_deadline_is_incomplete_never_the_fallback():
    rec = recording("apps-times-out-24g")
    m, replay, _ = measure(rec, deadline=2.5, step=1.0)  # its timeout was the 1.5 s left
    assert m == Measured("unavailable", error=TIMED_OUT)
    assert replay.calls == ["inventory_a", "apps"]


@pytest.mark.td("M5")
@pytest.mark.parametrize("apps", [Ran(1, ""), Ran(None, "", refused=True), Ran(None, "")], ids=str)
def test_a_failed_process_query_on_two_devices_is_free_only_on_each(apps):
    # As `two-devices-unknown`'s rows do: no device has attribution, and several are visible.
    for size in (24, 48):
        m, _, _ = measure(with_attempt(recording(f"two-devices-largest-{size}g"), 0, apps=apps))
        expected = CASES[f"two-devices-unknown-{size}g"]["expected"]
        assert [d.basis for d in m.devices] == ["free_only", "free_only"]
        assert [d.ollama_used_bytes for d in m.devices] == [None, None]
        assert [d.usable_bytes for d in m.devices] == [d.free_bytes for d in m.devices]
        assert list(m.warnings) == expected["warnings"]


@pytest.mark.td("M6")
def test_a_tree_error_on_every_attempt_of_a_transition_keeps_its_warning():
    error = "Ollama service not found"
    rec = recording(EVERY)
    for i in range(len(rec.attempts)):
        rec = with_attempt(rec, i, service_tree=Tree(frozenset(), error))
    m, _, _ = measure(rec)
    assert doc(m) == {**transition(4), "warnings": [f"attribution unavailable: {error}"]}


@pytest.mark.td("M6")
def test_a_tree_error_comes_before_the_trees_own_warnings():
    warning = "cgroup v1: re-parented runners are not found"
    tree = Tree(frozenset(), "service manager did not answer", (warning,))
    m, _, _ = measure(with_attempt(recording("tree-rows-unknown-24g"), 0, service_tree=tree))
    assert m.warnings == ("attribution unavailable: service manager did not answer", warning)


@pytest.mark.td("M6")
def test_the_cross_check_is_not_made_without_memory_in_api_ps():
    # One device, attribution available, no tree row with memory, and `/api/ps` holding
    # none (or failing): nothing to doubt, so the first attempt is reported.
    for ps in (([], None), (None, "ollama unreachable")):
        rec = with_attempt(recording("cross-check-fails-every-attempt-24g"), 0, api_ps=ps)
        m, replay, _ = measure(rec)
        assert replay.attempts_used == 1
        assert m.basis == "free_plus_ollama" and m.warnings == ()


@pytest.mark.td("M6")
def test_a_tree_read_with_a_warning_puts_it_in_the_report():
    warning = "cgroup v1: re-parented runners are not found"
    tree = Tree(frozenset({101}), None, (warning,))
    m, _, _ = measure(with_attempt(recording(IDLE), 0, service_tree=tree))
    assert m.warnings == (warning,)
    assert doc(m) == {**CASES[IDLE]["expected"], "warnings": [warning]}


@pytest.mark.td("M4")
@pytest.mark.parametrize("size", [24, 48])
def test_several_devices_warn_whether_or_not_api_ps_read(size):
    # Several devices come before a failed `/api/ps`: each device still warns.
    name = f"two-devices-unknown-{size}g"
    rec = with_attempt(recording(name), 0, api_ps=(None, "ollama unreachable"))
    m, _, _ = measure(rec)
    assert doc(m) == CASES[name]["expected"]
    assert len(m.warnings) == 2


@pytest.mark.td("M4")
def test_the_trees_warning_comes_before_the_devices():
    name = "two-devices-unknown-24g"
    warning = "cgroup v1: re-parented runners are not found"
    rec = recording(name)
    tree = replace(rec.attempts[0].service_tree, warnings=(warning,))
    m, _, _ = measure(with_attempt(rec, 0, service_tree=tree))
    assert m.warnings == (
        warning,
        "attribution unavailable on device 0: more than one visible device",
        "attribution unavailable on device 1: more than one visible device",
    )


def test_the_uuids_compare_case_insensitively():
    uuid = "GPU-ABCDEF00-0000-0000-0000-000000000000"
    row = ROW.replace("GPU-00000000", "GPU-ABCDEF00")
    rec = with_attempt(
        recording(IDLE),
        0,
        inventory_a=Ran(0, row),
        apps=Ran(0, f"{uuid.lower()}, 101, ollama.exe, 1000\n"),
        inventory_b=Ran(0, row.replace("ABCDEF", "abcdef")),
    )
    m, _, _ = measure(rec)
    assert m.devices[0].ollama_used_bytes == 1000 * MIB
    assert m.devices[0].uuid == uuid.replace("ABCDEF", "abcdef")  # B's, as B reports


# --- Q20: a bracketed `process_name` ------------------------------------------------------------

UNKNOWN_NAMES = ("[Insufficient Permissions]", "[N/A]")
U0_ID = "GPU-00000000-0000-0000-0000-000000000000"


@pytest.mark.td("M2")
@pytest.mark.parametrize("name", UNKNOWN_NAMES)
def test_a_bracketed_process_name_is_unknown_not_unexpected(name):
    # A non-admin `nvidia-smi` on Windows prints `[Insufficient Permissions]` for the name;
    # the capture tool maps it to `proc-<n>`, so the row is written here (Q20, proposed).
    for size in (24, 48):
        case = f"cross-check-fails-then-passes-{size}g"
        rec = recording(case)
        apps = Ran(0, f"GPU-00000000-0000-0000-0000-000000000000, 101, {name}, 16000\n")
        m, _, _ = measure(with_attempt(rec, 1, apps=apps))
        assert doc(m) == CASES[case]["expected"]  # credited through the tree, as ollama.exe
        assert m.unexpected_names == ()


@pytest.mark.td("M2")
@pytest.mark.parametrize(
    ("name", "base"), [("[x]\\proc-0", "proc-0"), ("[a] x [b]", "[a] x [b]"), ("[a]b", "[a]b")]
)
def test_a_name_only_partly_bracketed_is_still_compared(name, base):
    rec = recording("cross-check-fails-then-passes-24g")
    apps = Ran(0, f"GPU-00000000-0000-0000-0000-000000000000, 101, {name}, 16000\n")
    m, _, _ = measure(with_attempt(rec, 1, apps=apps))
    assert m.unexpected_names == ((101, base),)


# --- M8: `CUDA_VISIBLE_DEVICES` -----------------------------------------------------------------


@pytest.mark.td("M8")
@pytest.mark.parametrize("name", ["visible-empty", "visible-minus-one", "visible-mig"])
def test_a_hidden_or_mig_setting_runs_nothing(name):
    m, replay, host = measure(recording(name))
    assert doc(m) == CASES[name]["expected"]
    assert replay.calls == [] and host.seen == []


@pytest.mark.td("AS23")
@pytest.mark.parametrize("name", ["visible-empty", "visible-minus-one"])
def test_a_hidden_gpu_holds_the_light_with_its_own_reason(name):
    """A `none` from NVIDIA hiding every device is no proof of a node without a GPU: the
    light's reason names the setting that hid them, not a missing probe (#317 F1)."""
    m, _, _ = measure(recording(name))
    why = gpu_held(report(m, Context(), "unused"))
    assert why == (
        "GPU memory not confirmed free: no proof of release from 'none': "
        "CUDA_VISIBLE_DEVICES hides every GPU"
    )
    assert NO_PROBE_FOUND not in why


@pytest.mark.td("M8")
def test_a_uuid_entry_matches_in_any_case():
    # The placeholders' hex digits are all digits, so the case is changed in the test.
    rec = recording("visible-uuid-one-of-two-24g")
    upper = "GPU-00000000-0000-0000-0000-00000000000A"
    attempt = rec.attempts[0]
    rows = {
        k: Ran(0, getattr(attempt, k).stdout.replace("000000000001", "00000000000a"))
        for k in ("inventory_a", "apps", "inventory_b")
    }
    rec = with_attempt(replace(rec, cuda_visible_devices=upper), 0, **rows)
    m, _, _ = measure(rec)
    assert [d.uuid for d in m.devices] == ["GPU-00000000-0000-0000-0000-00000000000a"]
    assert m.devices[0].basis == "free_plus_ps"


@pytest.mark.td("M8")
def test_a_process_on_a_device_in_neither_set_is_malformed():
    rec = recording("hidden-device-process-24g")
    apps = Ran(0, "GPU-00000000-0000-0000-0000-000000000009, 101, ollama.exe, 1\n")
    m, _, _ = measure(with_attempt(rec, 0, apps=apps))
    assert m == Measured("unavailable", error="malformed nvidia-smi output")


@pytest.mark.td("M8")
def test_the_hidden_devices_figures_count_nowhere():
    # The hidden device's figures change between A and B; the visible one's agree.
    rec = recording("hidden-device-process-24g")
    b = rec.attempts[0].inventory_b
    moved = b.stdout.replace("17629, 6694", "1000, 23323")
    m, replay, _ = measure(with_attempt(rec, 0, inventory_b=Ran(0, moved)))
    assert doc(m) == CASES["hidden-device-process-24g"]["expected"]
    assert replay.attempts_used == 1


@pytest.mark.td("M8")
def test_an_entry_matching_nothing_in_inventory_b_is_fatal():
    # Each inventory is matched as it is: a device gone by B leaves an entry with no device.
    rec = recording("visible-uuid-one-of-two-24g")
    b = rec.attempts[0].inventory_b.stdout.splitlines(keepends=True)[0]  # device 0 alone
    m, replay, _ = measure(with_attempt(rec, 0, inventory_b=Ran(0, b)))
    assert m == Measured("unavailable", error="CUDA_VISIBLE_DEVICES entry matches no device")
    assert replay.calls[-1] == "inventory_b"


@pytest.mark.td("M8")
def test_indices_map_through_each_inventorys_own_bus_order():
    # Attempt 1's B lists the devices on swapped buses, so CUDA index 0 is device 0 there:
    # A and B show different devices, and attempt 2, as recorded, is reported.
    name = "visible-index-bus-order-24g"
    rec = recording(name)
    first = rec.attempts[0]
    swapped = (
        first.inventory_b.stdout.replace("00000000:01:00.0", "bus")
        .replace("00000000:00:00.0", "00000000:01:00.0")
        .replace("bus", "00000000:00:00.0")
    )
    rec = replace(rec, attempts=(replace(first, inventory_b=Ran(0, swapped)), first))
    m, replay, _ = measure(rec)
    assert replay.attempts_used == 2
    assert doc(m) == CASES[name]["expected"]


@pytest.mark.td("M8")
def test_uuid_entries_naming_every_device_show_them_all():
    name = "two-devices-largest-24g"
    every = f"{U0_ID},GPU-00000000-0000-0000-0000-000000000001"
    m, _, _ = measure(replace(recording(name), cuda_visible_devices=every))
    assert doc(m) == CASES[name]["expected"]


BUS_UNKNOWN = "pci.bus_id unknown or repeated: CUDA_VISIBLE_DEVICES indices cannot be mapped"
BUSES = {"bracketed": ("[N/A]", "[N/A]"), "repeated": ("00000000:00:00.0",) * 2}
BUSES |= {
    "one bracketed": ("[N/A]", "00000000:00:00.0"),
    "one empty": ("", "00000000:00:00.0"),
    "case only": ("0000000A:00:00.0", "0000000a:00:00.0"),
}


def with_buses(rec: Recording, call: str, buses: tuple[str, str]) -> Recording:
    """`call`'s inventory with its two rows' bus ids replaced (a form no fixture holds)."""
    rows = getattr(rec.attempts[0], call).stdout.splitlines(keepends=True)
    edited = "".join(
        r.rsplit(", ", 1)[0] + f", {bus}\n" for r, bus in zip(rows, buses, strict=True)
    )
    return with_attempt(rec, 0, **{call: Ran(0, edited)})


@pytest.mark.td("M8")
@pytest.mark.parametrize("call", ["inventory_a", "inventory_b"])
@pytest.mark.parametrize("buses", list(BUSES.values()), ids=list(BUSES))
def test_indices_need_known_distinct_bus_ids(call, buses):
    rec = with_buses(recording("visible-index-bus-order-24g"), call, buses)
    m, replay, _ = measure(rec)
    assert m == Measured("unavailable", error=BUS_UNKNOWN)
    assert replay.calls[-1] == call  # fatal there, no further call


@pytest.mark.td("M8")
@pytest.mark.parametrize("buses", list(BUSES.values()), ids=list(BUSES))
def test_uuids_and_every_device_need_no_bus_ids(buses):
    for name in ("visible-uuid-one-of-two-24g", "two-devices-largest-24g"):
        rec = recording(name)
        for call in ("inventory_a", "inventory_b"):
            rec = with_buses(rec, call, buses)
        m, _, _ = measure(rec)
        assert doc(m) == CASES[name]["expected"]


@pytest.mark.td("M8")
def test_the_default_setting_shows_every_device():
    assert NvidiaSettings("ollama-service").visible == Visible("all")
