"""The NVIDIA probe (TD-slice-4b §2.2; SPEC REQ-16): pure logic over the `Host` interface.

One sample is REQ-16's steps in order: inventory A, the process query, the Ollama service's
process tree, `/api/ps` and inventory B. The figures reported come from B. Memory is
credited to Ollama through the tree only, or, where a tree row's memory is unknown (WDDM's
`[N/A]`), through `/api/ps` (the fallback).

S4b-2 is built in three parts (§9). S4b-2a-1, this one, builds the sample, attribution
through a tree that reads and the multi-device paths, and reports the first complete
attempt. S4b-2a-2 adds the consistency check of A and B, its retries and the deadline's
cuts; until then a command's timeout is only the smaller of 2 s and what is left, and a
step run past the deadline reads as that step's own timeout. S4b-2b
adds a failed process query and a tree with an error (each the fallback), the cross-check
and `CUDA_VISIBLE_DEVICES`; until then those two failures raise `NotImplementedError`, which
the sampler reports as `capacity probe failed: NotImplementedError`. No route reads this
module before S4b-4.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from seriatim_node.capacity import (
    COMMAND_TIMEOUT_S,
    MIB,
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
    basename,
    is_ollama,
    parse_apps,
    parse_inventory,
)

# The report's fixed errors and warnings (§4).
MALFORMED = "malformed nvidia-smi output"
NVIDIA_TIMED_OUT = "nvidia-smi timed out"
NO_DEVICES = "nvidia-smi listed no devices"
ABANDONED = "an abandoned probe command is still running"
SEVERAL = "attribution unavailable on device {}: more than one visible device"

Basis = Literal["free_plus_ollama", "free_plus_ps", "free_only"]


@dataclass(frozen=True)
class NvidiaSettings:
    """What the probe reads of the settings. S4b-2b adds `CUDA_VISIBLE_DEVICES`."""

    ollama_service: str


@dataclass(frozen=True)
class Clock:
    """The monotonic time the deadline is on, and the wall time `Measured.at` is in."""

    monotonic: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time


SYSTEM_CLOCK = Clock()


class _Fatal(Exception):
    """A step that ends the measurement at once with its error (§2.2, "One sample")."""

    def __init__(self, error: str) -> None:
        super().__init__()
        self.error = error


@dataclass(frozen=True)
class _Sample:
    """One complete attempt."""

    b: list[InventoryRow]  # inventory B, in `index` order
    apps: list[AppRow]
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
    try:
        sample = _attempt(host, path, deadline, settings, clock)
    except _Fatal as e:
        return unavailable(e.error)
    return _measured(sample)


# --- One sample ---------------------------------------------------------------------------------


def _timeout(deadline: float, clock: Clock) -> float:
    """A step's timeout: the smaller of 2 s and what is left (§2.1)."""
    return min(COMMAND_TIMEOUT_S, deadline - clock.monotonic())


def _inventory(host: Host, path: str, deadline: float, clock: Clock) -> list[InventoryRow]:
    """Inventory A or B. Any failure is fatal."""
    ran = host.run((path, *INVENTORY[1:]), _timeout(deadline, clock))
    if ran.refused:
        raise _Fatal(ABANDONED)
    if ran.overflow:  # also when the child outlived the kill (exit_code None)
        raise _Fatal(MALFORMED)
    if ran.exit_code is None:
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


def _apps(
    host: Host, path: str, deadline: float, clock: Clock, uuids: dict[str, InventoryRow]
) -> list[AppRow]:
    """The process query, validated against inventory A's UUIDs."""
    ran = host.run((path, *APPS[1:]), _timeout(deadline, clock))
    if ran.overflow:
        raise _Fatal(MALFORMED)
    if ran.exit_code != 0:  # a timeout at its own 2 s, a refusal or a non-zero exit
        raise NotImplementedError("a failed process query's fallback is S4b-2b's")
    try:
        rows = parse_apps(ran.stdout)
    except Malformed:
        raise _Fatal(MALFORMED) from None
    if any(r.gpu_uuid.lower() not in uuids for r in rows):
        raise _Fatal(MALFORMED)
    return rows


def _tree(host: Host, settings: NvidiaSettings, deadline: float, clock: Clock) -> Tree:
    tree = host.service_tree(settings.ollama_service, _timeout(deadline, clock))
    if tree.error is not None:
        raise NotImplementedError("a tree error's fallback is S4b-2b's")
    return tree


def _ps(host: Host, deadline: float, clock: Clock) -> int | None:
    models, error = host.api_ps(_timeout(deadline, clock))
    if error is not None or models is None:
        return None
    return ps_vram(models)


def _attempt(
    host: Host, path: str, deadline: float, settings: NvidiaSettings, clock: Clock
) -> _Sample:
    """One attempt, in REQ-16's order, the tree read after the process query, so every Ollama
    process the query lists already existed when the tree was read."""
    a = {r.uuid.lower(): r for r in _inventory(host, path, deadline, clock)}
    apps = _apps(host, path, deadline, clock, a)
    tree = _tree(host, settings, deadline, clock)
    ps = _ps(host, deadline, clock)
    b = sorted(_inventory(host, path, deadline, clock), key=lambda r: r.index)
    return _Sample(b, apps, tree, ps, clock.wall())


# --- Whose memory -------------------------------------------------------------------------------


def _tree_rows(s: _Sample, device: InventoryRow) -> list[AppRow]:
    """The process rows on `device` whose PID is in Ollama's tree."""
    uuid = device.uuid.lower()
    return [r for r in s.apps if r.gpu_uuid.lower() == uuid and r.pid in s.tree.pids]


def _ollama_mib(s: _Sample, device: InventoryRow) -> int | None:
    """The tree's memory on `device`, in MiB; None when a tree row's is unknown, so
    attribution is unavailable there. An unknown row outside the tree changes nothing."""
    total = 0
    for r in _tree_rows(s, device):
        if r.used_mib is None:
            return None
        total += r.used_mib
    return total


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


def _measured(s: _Sample) -> Measured:
    """The attempt's report from inventory B: per device, attribution where it is available,
    else the fallback (§2.2, "Usable memory, per device")."""
    devices: list[Device] = []
    notes: list[str] = list(s.tree.warnings)
    names: dict[int, str] = {}
    for r in s.b:
        total, free = r.total_mib * MIB, r.free_mib * MIB
        ollama = _ollama_mib(s, r)
        ollama_used: int | None
        basis: Basis
        if ollama is not None:
            ollama_used, basis = ollama * MIB, "free_plus_ollama"
            for row in _tree_rows(s, r):  # credited: the name is cross-checked (Q20)
                if not is_ollama(row.process_name):
                    names.setdefault(row.pid, basename(row.process_name))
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
    return _node(s, devices, warnings=tuple(notes), unexpected_names=tuple(names.items()))
