"""The NVIDIA probe (TD-slice-4b §2.2; SPEC REQ-16): pure logic over the `Host` interface.

One measurement is up to `ATTEMPTS` samples (Q4), each REQ-16's steps in order: inventory A,
the process query, the Ollama service's process tree, `/api/ps` and inventory B. A and B
bracket the rest; the figures reported come from B (a transition report's: the smaller free
and the larger used of A and B). Memory is credited to Ollama through
the tree only, or, where a tree row's memory is unknown (WDDM's `[N/A]`), through `/api/ps`
(the fallback), as it is on every device when the process query failed or the tree could not
be read. Only the devices `CUDA_VISIBLE_DEVICES` leaves visible are reported, checked or
counted. The first attempt whose inventories agree and whose checks pass (`ollama_used ≤
min(used_A, used_B)`, and on one visible device the cross-check against `/api/ps`) is
reported; if none does, the last complete one decides (Q19, Q18).
"""
# CI: a push to main that changes this file mutates all of it (SPEC REQ-61; TD-slice-1 Appendix B).

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from seriatim_node.capacity import (
    COMMAND_TIMEOUT_S,
    MIB,
    TIMED_OUT,
    Device,
    Host,
    Measured,
    Tree,
    unavailable,
)
from seriatim_node.probe_raw import (
    APPS,
    INVENTORY,
    AppRow,
    InventoryRow,
    Malformed,
    Visible,
    basename,
    is_ollama,
    parse_apps,
    parse_inventory,
)

ATTEMPTS = 4  # the first and REQ-16's three retries (Q4)
# How far short of the deadline the clock may read after a step the deadline cut: Python's
# `time.monotonic` on Windows ticks every ~15.6 ms, so it can read one tick early.
CUT_SLACK_S = 0.05

# The report's fixed errors and warnings (§4).
MALFORMED = "malformed nvidia-smi output"
NVIDIA_TIMED_OUT = "nvidia-smi timed out"
NO_DEVICES = "nvidia-smi listed no devices"
ABANDONED = "an abandoned probe command is still running"
INVENTORY_CHANGED = "inventory changed"
CHECK_FAILED = "attribution cross-check failed"
SEVERAL = "attribution unavailable on device {}: more than one visible device"
TREE_FAILED = "attribution unavailable: {}"  # with the tree's own error (§4)
HIDES_EVERY_GPU = "CUDA_VISIBLE_DEVICES hides every GPU"
MIG_UNSUPPORTED = "MIG devices are not supported"
NO_MATCH = "CUDA_VISIBLE_DEVICES entry matches no device"
BUS_UNKNOWN = "pci.bus_id unknown or repeated: CUDA_VISIBLE_DEVICES indices cannot be mapped"

# A wholly bracketed field, one `[...]` and nothing else: no value. A `process_name` so
# (`[Insufficient Permissions]`, as a non-admin `nvidia-smi` on Windows prints it) is
# unknown, neither Ollama's nor unexpected (Q20); a `pci.bus_id` so can't order devices.
_BRACKETED = re.compile(r"\[[^\]]*\]")

Outcome = Literal["lists differ", "figures differ", "check failed", "agreed"]
Basis = Literal["free_plus_ollama", "free_plus_ps", "free_only"]


@dataclass(frozen=True)
class NvidiaSettings:
    """What the probe reads of the settings: the Ollama service's name, and
    `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` as `probe_raw.parse_visible` gives it."""

    ollama_service: str
    visible: Visible = Visible("all")


@dataclass(frozen=True)
class Clock:
    """The monotonic time the deadline is on, and the wall time `Measured.at` is in."""

    monotonic: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time


SYSTEM_CLOCK = Clock()


class _Cut(Exception):
    """The deadline cut the attempt short: it is incomplete, and the probe makes no further
    call (§2.2, "The deadline")."""


class _Fatal(Exception):
    """A step that ends the measurement at once with its error (§2.2, "One sample")."""

    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error


@dataclass(frozen=True)
class _Sample:
    """One complete attempt."""

    a: dict[str, InventoryRow]  # inventory A's visible rows by UUID, lower-cased
    b: list[InventoryRow]  # inventory B's visible rows, in `index` order
    apps: list[AppRow] | None  # every row, hidden devices' too; None: the query failed
    tree: Tree
    ps: int | None  # Σ size_vram; None: `/api/ps` failed
    at: float  # the wall time inventory B returned


def ps_vram(models: list[Any]) -> int | None:
    """Σ `size_vram` over `/api/ps`'s models; None when a model's is missing or anything but
    an integer of 0 or more (a bool is not one), so the read counts as failed (§2.2)."""
    total = 0
    for m in models:
        v = m.get("size_vram") if isinstance(m, dict) else None
        if type(v) is not int or v < 0:
            return None
        total += v
    return total


def probe(
    host: Host,
    path: str,
    deadline: float,
    *,
    settings: NvidiaSettings,
    clock: Clock = SYSTEM_CLOCK,
) -> Measured:
    """The NVIDIA report (§2.2). `path` is `nvidia-smi`'s, as `which` gave it; `deadline` is
    a monotonic instant. Bound to `settings` and `clock`, it is `capacity.NvidiaProbe`."""
    if settings.visible.kind == "none":  # empty or `-1`: nothing is run
        return Measured("none", warnings=(HIDES_EVERY_GPU,))
    if any(u.startswith("MIG-") for u in settings.visible.uuids):  # refused before any run
        return unavailable(MIG_UNSUPPORTED)
    last: tuple[_Sample, Outcome] | None = None
    for _ in range(ATTEMPTS):
        try:
            sample = _attempt(host, path, deadline, settings, clock)
        except _Cut:
            break
        except _Fatal as e:
            return unavailable(e.error)
        outcome = _outcome(sample)
        if outcome == "agreed":
            return _measured(sample, attribution=True)
        last = (sample, outcome)
    if last is None:
        return unavailable(TIMED_OUT)
    sample, outcome = last  # no attempt agreed: the last complete one decides (Q19)
    if outcome == "lists differ":
        return unavailable(INVENTORY_CHANGED)
    if outcome == "figures differ":
        return _transition(sample)
    return _measured(sample, attribution=False, warnings=(CHECK_FAILED,))  # Q18


# --- One sample ---------------------------------------------------------------------------------


def _timeout(deadline: float, clock: Clock) -> float:
    """A step's timeout: the smaller of 2 s and what is left. With nothing left the step
    never starts, and the attempt is cut."""
    left = deadline - clock.monotonic()
    if left <= 0:
        raise _Cut
    return min(COMMAND_TIMEOUT_S, left)


def _run_cut(timeout: float) -> bool:
    """Whether a command that timed out was cut by the deadline rather than timing out at
    its own 2 s: its timeout was what was left (§2.1). A host can't time a command out
    before its timeout, so no clock is read."""
    return timeout < COMMAND_TIMEOUT_S


def _error_cut(timeout: float, deadline: float, clock: Clock) -> bool:
    """Whether the tree's or `/api/ps`'s error was the deadline's: its timeout was what was
    left, and the clock is at or past the deadline, within `CUT_SLACK_S` (§2.1)."""
    return timeout < COMMAND_TIMEOUT_S and clock.monotonic() >= deadline - CUT_SLACK_S


def _inventory(host: Host, path: str, deadline: float, clock: Clock) -> list[InventoryRow]:
    """Inventory A or B. Any failure is fatal; a cut is not a failure."""
    timeout = _timeout(deadline, clock)
    ran = host.run((path, *INVENTORY[1:]), timeout)
    if ran.refused:
        raise _Fatal(ABANDONED)
    if ran.overflow:  # also when the child outlived the kill (exit_code None)
        raise _Fatal(MALFORMED)
    if ran.exit_code is None:
        if _run_cut(timeout):
            raise _Cut
        raise _Fatal(NVIDIA_TIMED_OUT)
    if ran.exit_code != 0:
        raise _Fatal(f"nvidia-smi exited {ran.exit_code}")
    try:
        rows = parse_inventory(ran.stdout)
    except Malformed:
        raise _Fatal(MALFORMED) from None
    if not rows:
        raise _Fatal(NO_DEVICES)
    return rows


def _shown(rows: list[InventoryRow], visible: Visible) -> frozenset[str]:
    """The UUIDs (lower-cased) of the rows `CUDA_VISIBLE_DEVICES` leaves visible, chosen in
    the unfiltered inventory: by full UUID, any case, or by index in the `pci.bus_id` order
    (compared as text, any case), never by `nvidia-smi`'s own `index`. An entry that matches
    nothing is fatal, and so, for indices, is a bus id that is empty, bracketed or repeated,
    since the order can't then be known (§2.2, "Which devices")."""
    if visible.kind == "all":
        return frozenset(r.uuid.lower() for r in rows)
    if visible.kind == "uuids":
        listed = {r.uuid.lower() for r in rows}
        wanted = frozenset(u.lower() for u in visible.uuids)
        if not wanted <= listed:
            raise _Fatal(NO_MATCH)
        return wanted
    buses = [r.bus_id.lower() for r in rows]
    if len(set(buses)) < len(buses) or any(not b or _BRACKETED.fullmatch(b) for b in buses):
        raise _Fatal(BUS_UNKNOWN)
    by_bus = sorted(rows, key=lambda r: r.bus_id.lower())
    if any(i >= len(by_bus) for i in visible.indices):
        raise _Fatal(NO_MATCH)
    return frozenset(by_bus[i].uuid.lower() for i in visible.indices)


def _apps(
    host: Host, path: str, deadline: float, clock: Clock, uuids: dict[str, InventoryRow]
) -> list[AppRow] | None:
    """The process query, validated against inventory A's UUIDs, all of them. None: it
    failed (a timeout at its own 2 s, a refusal or a non-zero exit), so attribution is
    unavailable on every device."""
    timeout = _timeout(deadline, clock)
    ran = host.run((path, *APPS[1:]), timeout)
    if ran.overflow:  # malformed even if it ran out at the deadline: never a cut
        raise _Fatal(MALFORMED)
    if ran.exit_code is None and not ran.refused and _run_cut(timeout):
        raise _Cut
    if ran.exit_code != 0:
        return None
    try:
        rows = parse_apps(ran.stdout)
    except Malformed:
        raise _Fatal(MALFORMED) from None
    if any(r.gpu_uuid.lower() not in uuids for r in rows):
        raise _Fatal(MALFORMED)
    return rows


def _tree(host: Host, settings: NvidiaSettings, deadline: float, clock: Clock) -> Tree:
    """The service's tree. One with an error (not the deadline's) is returned as it is:
    attribution is then unavailable on every device."""
    timeout = _timeout(deadline, clock)
    tree = host.service_tree(settings.ollama_service, timeout)
    if tree.error is not None and _error_cut(timeout, deadline, clock):
        raise _Cut
    return tree


def _ps(host: Host, deadline: float, clock: Clock) -> int | None:
    timeout = _timeout(deadline, clock)
    models, error = host.api_ps(timeout)
    if error is not None and _error_cut(timeout, deadline, clock):
        raise _Cut
    if error is not None or models is None:
        return None
    return ps_vram(models)


def _attempt(
    host: Host, path: str, deadline: float, settings: NvidiaSettings, clock: Clock
) -> _Sample:
    """One attempt, in REQ-16's order, the tree read after the process query, so every Ollama
    process the query lists already existed when the tree was read. Each output is validated
    unfiltered; only then are the hidden devices' inventory rows dropped (§2.2, "The
    order")."""
    rows_a = _inventory(host, path, deadline, clock)
    shown_a = _shown(rows_a, settings.visible)
    apps = _apps(host, path, deadline, clock, {r.uuid.lower(): r for r in rows_a})
    tree = _tree(host, settings, deadline, clock)
    ps = _ps(host, deadline, clock)
    rows_b = _inventory(host, path, deadline, clock)
    shown_b = _shown(rows_b, settings.visible)
    at = clock.wall()
    a = {r.uuid.lower(): r for r in rows_a if r.uuid.lower() in shown_a}
    b = sorted((r for r in rows_b if r.uuid.lower() in shown_b), key=lambda r: r.index)
    # The process rows need no filter of their own: each is read only through its visible
    # device's UUID (`_tree_rows`), so a hidden device's rows count nowhere.
    return _Sample(a, b, apps, tree, ps, at)


# --- Whose memory, and the consistency check ----------------------------------------------------


def _tree_rows(s: _Sample, device: InventoryRow) -> list[AppRow]:
    """The process rows on `device` whose PID is in Ollama's tree."""
    uuid = device.uuid.lower()
    return [r for r in s.apps or () if r.gpu_uuid.lower() == uuid and r.pid in s.tree.pids]


def _ollama_mib(s: _Sample, device: InventoryRow) -> int | None:
    """The tree's memory on `device`, in MiB; None when attribution is unavailable there: the
    process query failed, the tree has an error, or a tree row's memory is unknown. An
    unknown row outside the tree changes nothing."""
    if s.apps is None or s.tree.error is not None:
        return None
    total = 0
    for r in _tree_rows(s, device):
        if r.used_mib is None:
            return None
        total += r.used_mib
    return total


def _differ(a: int, b: int, total: int) -> bool:
    """Outside 1 % of `total`, in integers."""
    return 100 * abs(a - b) > total


def _outcome(s: _Sample) -> Outcome:
    """The attempt's outcome, tested in §2.2's order."""
    if set(s.a) != {r.uuid.lower() for r in s.b} or any(
        s.a[r.uuid.lower()].total_mib != r.total_mib for r in s.b
    ):
        return "lists differ"
    for r in s.b:
        a = s.a[r.uuid.lower()]
        if _differ(a.used_mib, r.used_mib, r.total_mib) or _differ(
            a.free_mib, r.free_mib, r.total_mib
        ):
            return "figures differ"
    for r in s.b:
        ollama = _ollama_mib(s, r)
        if ollama is not None and ollama > min(s.a[r.uuid.lower()].used_mib, r.used_mib):
            return "check failed"
    # The cross-check (REQ-16): on one visible device whose attribution is available,
    # `/api/ps` holding memory while no tree row on it does.
    if len(s.b) == 1 and s.ps and _ollama_mib(s, s.b[0]) == 0:
        return "check failed"
    return "agreed"


# --- The report ---------------------------------------------------------------------------------


def _node(s: _Sample, devices: list[Device], **fields: Any) -> Measured:
    """The node's figure: the largest device's, a tie to the lowest index (`devices` is in
    index order, and `max` keeps the first)."""
    best = max(devices, key=lambda d: d.usable_bytes)
    return Measured(
        "nvidia-smi",
        usable_bytes=best.usable_bytes,
        basis=best.basis,
        devices=tuple(devices),
        at=s.at,
        **fields,
    )


def _measured(s: _Sample, *, attribution: bool, warnings: tuple[str, ...] = ()) -> Measured:
    """The attempt's report from inventory B: per device, attribution where it is available
    (and `attribution` allows it), else the fallback (§2.2, "Usable memory, per device")."""
    devices: list[Device] = []
    notes: list[str] = list(_tree_warnings(s))
    names: dict[int, str] = {}
    for r in s.b:
        total, free = r.total_mib * MIB, r.free_mib * MIB
        ollama = _ollama_mib(s, r) if attribution else None
        ollama_used: int | None
        basis: Basis
        if ollama is not None:
            ollama_used, basis = ollama * MIB, "free_plus_ollama"
            for row in _tree_rows(s, r):  # credited: the name is cross-checked (Q20)
                name = row.process_name
                if not is_ollama(name) and not _BRACKETED.fullmatch(name):
                    names.setdefault(row.pid, basename(name))
        elif len(s.b) > 1:
            ollama_used, basis = None, "free_only"
            notes.append(SEVERAL.format(r.index))
        elif s.ps is None:
            ollama_used, basis = None, "free_only"
        else:
            ollama_used, basis = min(s.ps, total - free), "free_plus_ps"
        devices.append(
            Device(
                index=r.index,
                uuid=r.uuid,
                name=r.name,
                total_bytes=total,
                used_bytes=r.used_mib * MIB,
                free_bytes=free,
                ollama_used_bytes=ollama_used,
                usable_bytes=free if ollama_used is None else min(total, free + ollama_used),
                basis=basis,
            )
        )
    return _node(s, devices, warnings=(*notes, *warnings), unexpected_names=tuple(names.items()))


def _transition(s: _Sample) -> Measured:
    """Figures differed on the last complete attempt: every device `free_only` from it, the
    smaller free and the larger used of A and B, and `transition` (REQ-16). The tree's
    warnings stay, as in every report (§2.2, step 3); no device's `free_only` warning is
    added, every device being `free_only` by this rule."""
    devices = []
    for r in s.b:
        a = s.a[r.uuid.lower()]
        free = min(a.free_mib, r.free_mib) * MIB
        devices.append(
            Device(
                index=r.index,
                uuid=r.uuid,
                name=r.name,
                total_bytes=r.total_mib * MIB,
                used_bytes=max(a.used_mib, r.used_mib) * MIB,
                free_bytes=free,
                ollama_used_bytes=None,
                usable_bytes=free,
                basis="free_only",
            )
        )
    return _node(s, devices, transition=True, warnings=_tree_warnings(s))


def _tree_warnings(s: _Sample) -> tuple[str, ...]:
    """The tree's warnings, which every report carries: its error's, then its own (§4)."""
    if s.tree.error is None:
        return s.tree.warnings
    return (TREE_FAILED.format(s.tree.error), *s.tree.warnings)
