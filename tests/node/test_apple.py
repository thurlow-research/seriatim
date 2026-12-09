"""`apple.py` (TD-slice-4b §2.3): M9 to M11 (S4b-3).

Each case of `apple.json` is replayed through `ReplayHost` and its whole report compared with
the case's `expected`, written from the raw figures by REQ-16's rules (SPEC §8.1), the
context settings and `measured_at` aside. Every case is the one darwin recording, or derived
from it by the edit it states (Q13). The three ways Metal can't be read (the binding
missing, its import failing, no device) are one answer to the probe, `metal()` None, which
a recording holds as `null`; `RealHost.metal` gives it for each, which `test_host.py`
checks. Values no real Mac gives (a negative figure, a zero total) are edits of a case made
here.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from seriatim_node import apple
from seriatim_node.capacity import (
    Context,
    Measured,
    Metal,
    Recording,
    ReplayHost,
    SysctlFailed,
    SysctlMissing,
    parse_recording,
    report,
)
from seriatim_node.capture import check_sanitised

PROBES = Path(__file__).parents[1] / "fixtures" / "probes"
CASES: dict[str, Any] = json.loads((PROBES / "apple.json").read_text(encoding="utf-8"))["cases"]
SOURCE = "capacity-darwin-20261209T082427Z-74655.json"
CONTEXT_KEYS = ("default_num_ctx", "kv_cache_type", "flash_attention", "measured_at")
SIZE = re.compile(r"-(128|96)g$")
BASE = "metal-wired-unset-128g"  # the recording as it is

IDS = {
    "M9": (
        "metal-wired-unset",
        "metal-wired-raised-below-total",
        "metal-wired-raised-above-total",
        "metal-wired-unreadable",
        "metal-wired-missing",
    ),
    "M10": (
        "no-metal-wired-raised",
        "no-metal-wired-unset",
        "no-metal-wired-unreadable",
        "no-metal-arm64-zero",
        "no-metal-arm64-missing",
        "no-metal-arm64-unreadable",
        "no-unified-memory",
        "intel-mac-arm64-missing",
        "intel-mac-arm64-zero",
        "metal-arm64-unreadable",
        "memsize-unreadable",
        "memsize-missing",
    ),
    "M11": (
        "pressure-warn",
        "pressure-critical",
        "pressure-zero",
        "pressure-three",
        "pressure-eight",
        "pressure-unreadable",
        "pressure-missing",
    ),
}


def shape(name: str) -> str:
    return SIZE.sub("", name)


def td_id(name: str) -> str:
    return next(tid for tid, shapes in IDS.items() if shape(name) in shapes)


def recording(name: str) -> Recording:
    return parse_recording(CASES[name]["recorded"])


def measure(rec: Recording) -> tuple[Measured, ReplayHost]:
    host = ReplayHost(rec)
    return apple.probe(host, 0.0), host  # the deadline is unused: even a passed one


def doc(m: Measured) -> dict[str, object]:
    d = report(m, Context(), "unused")
    return {k: v for k, v in d.items() if k not in CONTEXT_KEYS}


def with_sysctl(rec: Recording, oid: str, value: Any) -> Recording:
    return replace(rec, sysctl={**rec.sysctl, oid: value})


def with_metal(rec: Recording, metal: Metal | None) -> Recording:
    return replace(rec, metal=metal)


# --- The fixture's cases ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", [pytest.param(n, marks=pytest.mark.td(td_id(n)), id=n) for n in CASES]
)
def test_each_case_reports_its_expected_report(name):
    case = CASES[name]
    m, host = measure(recording(name))
    assert doc(m) == case["expected"]
    assert host.attempts_used == case["attempts_used"] == 0
    assert "which" not in host.calls  # the Apple probe never asks for `nvidia-smi`
    assert host.calls[0] == "metal"
    assert m.at is None  # the sampler stamps the end of the measurement
    assert m.devices == ()


def test_every_case_is_the_recording_or_derived_sanitised_and_at_two_sizes():
    shapes: dict[str, set[str]] = {}
    for name, case in CASES.items():
        assert check_sanitised(case["recorded"]) == [], name
        assert case["recorded"]["platform"] == "darwin"
        if name == BASE:
            assert case["derived"] is None
        else:
            assert case["derived"]["from"] == SOURCE and case["derived"]["edit"], name
        sized = SIZE.search(name)
        if sized:
            shapes.setdefault(shape(name), set()).add(sized.group(1))
            assert case["expected"]["total_bytes"] == int(sized.group(1)) * 1024**3
        else:  # only a report with no memory figure is at one size (Q13)
            assert case["expected"]["source"] in ("unavailable", "none"), name
    assert all(sizes == {"128", "96"} for sizes in shapes.values()), shapes
    assert {s for group in IDS.values() for s in group} == {shape(n) for n in CASES}


# --- M9 and M10: what is read, and when ---------------------------------------------------------


@pytest.mark.td("M9")
def test_arm64_is_read_though_metal_is_readable():
    _, host = measure(recording(BASE))
    assert host.calls == ["metal", "sysctl", "sysctl", "sysctl", "sysctl"]  # arm64 first


@pytest.mark.td("M10")
@pytest.mark.parametrize("arm64", [SysctlMissing(), 0])
def test_an_intel_mac_whose_metal_is_unified_is_none(arm64):
    # Its integrated GPU reports unified memory; only hw.optional.arm64 tells it apart.
    rec = with_sysctl(recording(BASE), "hw.optional.arm64", arm64)
    assert rec.metal == Metal(True, 115448725504)
    m, host = measure(rec)
    assert m == Measured("none")
    assert host.calls == ["metal", "sysctl"]


@pytest.mark.td("M10")
def test_without_unified_memory_nothing_more_is_read():
    _, host = measure(recording("no-unified-memory"))
    assert host.calls == ["metal"]
    _, host = measure(recording("no-metal-arm64-zero"))
    assert host.calls == ["metal", "sysctl"]


@pytest.mark.td("M10")
@pytest.mark.parametrize("value", [2, -1])
def test_only_an_arm64_of_1_is_apple_silicon(value):
    rec = with_sysctl(recording("no-metal-wired-raised-128g"), "hw.optional.arm64", value)
    assert measure(rec)[0] == Measured("none")


@pytest.mark.td("M10")
@pytest.mark.parametrize("total", [0, -1])
def test_a_total_that_is_no_size_is_unreadable(total):
    m, host = measure(with_sysctl(recording(BASE), "hw.memsize", total))
    assert m == Measured("unavailable", error="hw.memsize unreadable")
    assert host.calls == ["metal", "sysctl", "sysctl"]  # arm64, the total, nothing after it


@pytest.mark.td("M9")
def test_a_total_of_one_byte_is_a_total():
    m, _ = measure(with_sysctl(recording(BASE), "hw.memsize", 1))
    assert (m.total_bytes, m.usable_bytes) == (1, 1)  # Metal's budget, capped at the total
    assert m.basis == "recommended_working_set"


@pytest.mark.td("M9")
def test_metals_budget_is_capped_at_the_total_and_only_there():
    total = 137438953472
    for rmws, usable in ((total + 1, total), (total, total), (total - 1, total - 1)):
        m, _ = measure(with_metal(recording(BASE), Metal(True, rmws)))
        assert (m.usable_bytes, m.basis) == (usable, "recommended_working_set")


@pytest.mark.td("M9")
def test_a_negative_wired_limit_is_read_as_failed():
    m, _ = measure(with_sysctl(recording(BASE), "iogpu.wired_limit_mb", -1))
    assert doc(m) == CASES["metal-wired-unreadable-128g"]["expected"]
    m, _ = measure(with_sysctl(recording("no-metal-wired-raised-128g"), "iogpu.wired_limit_mb", -1))
    assert doc(m) == CASES["no-metal-wired-unreadable"]["expected"]


@pytest.mark.td("M9")
def test_a_wired_limit_of_one_mib_is_raised():
    m, _ = measure(with_sysctl(recording(BASE), "iogpu.wired_limit_mb", 1))
    assert (m.usable_bytes, m.basis, m.wired_limit_mb) == (1_048_576, "wired_limit", 1)


@pytest.mark.td("M9")
def test_a_working_set_of_zero_is_metals_answer():
    rec = with_metal(recording(BASE), Metal(True, 0))
    m, host = measure(rec)
    assert (m.usable_bytes, m.basis) == (0, "recommended_working_set")
    assert host.calls == ["metal", "sysctl", "sysctl", "sysctl", "sysctl"]


@pytest.mark.td("M10")
def test_a_negative_working_set_is_as_if_metal_were_unreadable():
    rec = with_metal(recording(BASE), Metal(True, -1))
    m, host = measure(rec)
    assert doc(m) == CASES["no-metal-wired-unset"]["expected"]
    assert host.calls[:2] == ["metal", "sysctl"]  # arm64 read, as with Metal unreadable
    # Nor does Metal's `has_unified_memory` then decide: arm64 does.
    rec = with_sysctl(with_metal(rec, Metal(False, -1)), "iogpu.wired_limit_mb", 98304)
    assert measure(rec)[0].basis == "wired_limit"


@pytest.mark.td("M10")
def test_a_failed_arm64_read_stops_before_the_total():
    rec = with_sysctl(recording("no-metal-wired-raised-128g"), "hw.optional.arm64", SysctlFailed())
    m, host = measure(rec)
    assert m == Measured("unavailable", error="hw.optional.arm64 unreadable")
    assert host.calls == ["metal", "sysctl"]


# --- M11: the rest of the report stands ---------------------------------------------------------


@pytest.mark.td("M11")
@pytest.mark.parametrize("size", ["128", "96"])
def test_pressure_changes_nothing_else(size):
    base = CASES[f"metal-wired-unset-{size}g"]["expected"]
    for name in IDS["M11"]:
        expected = dict(CASES[f"{name}-{size}g"]["expected"])
        pressure, error = expected.pop("memory_pressure"), expected.pop("pressure_error", None)
        assert expected == {k: v for k, v in base.items() if k != "memory_pressure"}
        assert (pressure is None) == (error is not None)


@pytest.mark.td("M11")
def test_each_level_maps_and_no_other_does():
    assert apple.PRESSURE == {1: "normal", 2: "warn", 4: "critical"}
    for level in (-1, 5, 16):
        m, _ = measure(with_sysctl(recording(BASE), "kern.memorystatus_vm_pressure_level", level))
        assert (m.memory_pressure, m.pressure_error) == (None, f"pressure level {level} not mapped")
