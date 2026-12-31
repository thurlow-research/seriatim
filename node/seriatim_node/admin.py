"""The admin offline/online switch: its lock and its one commit point (SPEC REQ-19a;
TD-slice-4c §2.2).

`state.py` owns the file. This module owns what the process believes: the published state,
whether it is persisted, and the order in which changes reach the file and then memory.

- **One commit point.** A change takes the switch's own admin lock (never the gate's),
  writes the new state in a worker thread, then publishes it in one synchronous step on the
  event loop. Admission reads `offline` synchronously, so a publish and an admission never
  interleave. From the write to the publish the work is shielded from cancellation: from
  anyio's cancel scopes, and from asyncio's `Task.cancel()`, which a server shutting down
  uses and anyio's shield does not stop (#232). The admin lock is held until the publish.
- **Fail closed.** A lost or unreadable file starts the node offline in a new epoch, in
  memory only (`persisted` false), so the next call writes whatever it is.

S4c-2b builds the switch itself. The routes, the refusal step, status and health use it
from S4c-2c, and the traffic light and the unloader join it in S4c-3 (TD §9).
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import anyio.to_thread
import httpx

from seriatim_node import state as st
from seriatim_node.capacity import MIB
from seriatim_node.gate import Gate
from seriatim_node.status import _json as status_json  # status's strict parser (#306 F10)

if TYPE_CHECKING:
    from seriatim_node.capacity import CapacitySampler

log = logging.getLogger(__name__)


async def _to_completion[T](work: Coroutine[Any, Any, T]) -> T:
    """Run `work` to its end in a task of its own, whatever cancels this task meanwhile.

    anyio's shield holds off anyio's own cancellations only. A server shutting down cancels
    the request's task with asyncio's `Task.cancel()`, once or more. Here each lands on
    `asyncio.shield`, the work goes on, and the cancellation is raised again once the work
    has ended (the first one, with its message), so the caller's `async with` releases the
    admin lock only after the write and any publish. If the work itself raised, its error
    wins over a pending cancellation. The same pattern as `proxy._uninterrupted`, returning
    the work's value."""
    task = asyncio.ensure_future(work)
    pending: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as e:
            pending = pending or e
    result = task.result()
    if pending is not None:
        raise pending
    return result


@dataclass(frozen=True)
class Result:
    """A call's outcome. `error` is set for a failed write (500 `INTERNAL`); `state` is then
    what memory holds afterwards. That follows the write result, not the side of the rename:
    `FailedBefore` leaves memory unchanged (for a refused `online`, even after the rename,
    when the file may say online); `FailedAfter` publishes the new state, including an
    `offline` the ownership check refused before or after the rename (in memory only, in a
    new epoch at revision 0, #243 F9)."""

    state: st.AdminState
    changed: bool
    # The light as the call left it, read at its commit point before the unloader can run,
    # so a fresh `offline` answers yellow even when the unload ends before the reply (#306 F8).
    light: Light
    error: str | None = None


def _rfc3339(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# TD-slice-4c §6: constants, not settings.
QUIET_POLL_S = 1.0
UNLOAD_CONFIRM_S = 15.0
UNLOAD_TIMEOUT_S = 10.0
# The re-check while red, and the retry delay's cap, for a switch built without the lifespan:
# the lifespan passes `SERIATIM_NODE_UNLOAD_RECHECK_S` (S4c-3d), whose default this is.
UNLOAD_RECHECK_S = 30.0

JOBS_FINISHING = "jobs finishing"
SLOT_STUCK = "slot stuck"
UNLOADING_MODELS = "unloading models"
NOT_CONFIRMED = f"not confirmed within {UNLOAD_CONFIRM_S:g} s"


BODY_LIMIT = 1 << 20  # as status's `/api/ps` read (TD-slice-4a Q13)
IDENTITY = {"Accept-Encoding": "identity"}  # as status's read; any other is refused (#306 F4)


GPU_NOT_CONFIRMED = "GPU memory not confirmed free"
NO_PROOF = "no proof of release from"
NO_PROBE_FOUND = (
    f"{NO_PROOF} 'none': no GPU probe ran; "
    "on a node with no GPU set SERIATIM_NODE_CAPACITY_PROBE=cpu-only"
)


NO_BASELINE = "no reading before the unload"
UNKNOWN_SHARE = "Ollama's share of device"
# Ruling A on #133 (#342 F1, F10): red needs a release measured in this offline period.
NO_RELEASE = (
    "no release measured: no model holding GPU memory was listed and measured since the node "
    "went offline or the GPU was last shown free"
)
UNPLACED = "listed with no process holding it, on no device the reading can name"
OVER = "reads more free and Ollama memory than its total"
# A listing whose measurement going online cut off (#342 F10): held until a restart.
UNMEASURED = "a listed model's release was not measured"
# Reasons no later reading in the window can change: the pass fails at once on them.
FINAL = (NO_PROOF, NO_BASELINE, UNKNOWN_SHARE, NO_RELEASE, UNPLACED, UNMEASURED)
ESTIMATED = "share only estimated from /api/ps"
UNATTRIBUTED = "not shown back: Ollama listed it with no process holding it"
# Seriatim's recovery rule (TD-slice-4c §2.3): free memory back by at least 80% of what
# the unloaded runner held, stricter than Ollama's `waitForVRAMRecovery` (75%, then a timeout).
RECOVERED_SHARE = (4, 5)
# Tries in all for a reading before the unloads, `QUIET_POLL_S` apart.
BASELINE_TRIES = 3

# A device as read: uuid -> (index, free, total, Ollama's share).
Devices = dict[str, tuple[int, int, int, int]]


def _read_devices(doc: dict[str, object], *, estimate: bool = False) -> Devices | str:
    """An NVIDIA reading's devices, or why it can't be judged: a transition, no device, or
    a device without its index, uuid, free and total memory and Ollama's share. The share
    is measured (`free_plus_ollama`) or, where `estimate` allows, the `free_plus_ps` credit
    from `/api/ps`, which sets a target but can't show a release (#342 F8)."""
    if doc.get("transition"):
        return f"{GPU_NOT_CONFIRMED}: GPU memory changing"
    devices = doc.get("devices")
    if not isinstance(devices, list) or not devices:
        return f"{GPU_NOT_CONFIRMED}: no device measured"
    out: Devices = {}
    for d in devices:
        if not isinstance(d, dict):
            return f"{GPU_NOT_CONFIRMED}: no device measured"
        index, uuid, free, total, used = (
            d.get(k) for k in ("index", "uuid", "free_bytes", "total_bytes", "ollama_used_bytes")
        )
        basis = d.get("basis")
        if basis not in ("free_plus_ollama", "free_plus_ps") or not _count(used):
            return f"{GPU_NOT_CONFIRMED}: {UNKNOWN_SHARE} {index} unknown"
        if basis == "free_plus_ps" and not estimate:
            # Not final: the process query may answer next time, or the runner exit.
            return f"{GPU_NOT_CONFIRMED}: device {index}'s Ollama {ESTIMATED}"
        if not (_count(index) and isinstance(uuid, str) and _count(free) and _count(total)):
            return f"{GPU_NOT_CONFIRMED}: device {index} not fully measured"
        out[uuid] = (index, free, total, used)  # type: ignore[assignment]  # checked above
    over = [d[0] for d in out.values() if d[1] + d[3] > d[2]]
    if over:
        # Its negative rest would hide another's (#342 F26). The readings are
        # inconsistent, and a larger discrepancy can make a target no reading
        # reaches (#364).
        return f"{GPU_NOT_CONFIRMED}: device {over[0]} {OVER}"  # read again
    return out


def _count(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _mib(n: int) -> int:
    return -(-n // MIB)


def _share(n: int) -> int:
    """80% of `n`, rounded up (`RECOVERED_SHARE`)."""
    num, den = RECOVERED_SHARE
    return -(-n * num // den)


def gpu_held(doc: dict[str, object]) -> Devices | str | None:
    """A capacity reading taken after the empty list (TD-slice-4c §2.3; ruling A on #133:
    red needs proof): None when there is nothing to wait for, the reason when it can't
    prove a release, or an NVIDIA reading's devices, for `gpu_recovered`.
    Apple's unified memory has nothing to wait for. `none` is no evidence of a node
    without a GPU (#313), so it stays yellow: with no warning it is `auto` finding no probe,
    which a discrete GPU whose tool is missing reads the same, or a pinned `none`, which
    turns the probe off on a node that may still have a GPU (#317 F2); with one it is a
    probe that ran and says why it saw no GPU (NVIDIA's `CUDA_VISIBLE_DEVICES hides every
    GPU`), and the reason names that (#317 F1). The operator's `cpu-only` never takes a
    reading (`_gpu_free`). An NVIDIA reading with Ollama holding memory on any device is a
    new allocation, never a release (#310, #306 F18)."""
    source = doc.get("source")
    if source == "apple-metal":
        return None
    if source == "unavailable":
        return f"{GPU_NOT_CONFIRMED}: {doc.get('error')}"
    if source == "none":
        warnings = doc.get("warnings")
        if isinstance(warnings, list) and warnings:
            return f"{GPU_NOT_CONFIRMED}: {NO_PROOF} 'none': {'; '.join(map(str, warnings))}"
        return f"{GPU_NOT_CONFIRMED}: {NO_PROBE_FOUND}"
    if source != "nvidia-smi":
        return f"{GPU_NOT_CONFIRMED}: {NO_PROOF} {source!r}"
    devices = _read_devices(doc)
    if isinstance(devices, str):
        return devices
    for index, _, _, used in devices.values():
        if used > 0:
            return f"{GPU_NOT_CONFIRMED}: Ollama holds {_mib(used)} MiB on device {index}"
    return devices


def _unnamed_run(
    run: dict[str, tuple[int, int]],
    new: Baseline,
    devices: Devices | None,
    applied: dict[str, int],
) -> dict[str, tuple[int, int]]:
    """The unnamed run after the reading `new` (#375): a listing ends it; a reading with no
    listing records, per device it measured, its rise as seen and the part it added to the
    target. A reading at or above the pending target adds nothing, so a later, larger
    share isn't masked by it, though the same rise read again still adds nothing (#346)."""
    if new.last is not None:
        return {}
    out = dict(run)
    for uuid, (_, target) in new.devices.items():
        got = (devices or {}).get(uuid)
        rise = max(target - got[1], 0) if got is not None else 0
        added = applied.get(uuid, 0)
        seen0, added0 = out.get(uuid, (0, 0))
        out[uuid] = (max(seen0, rise), added0 + added)
    return out


@dataclass(frozen=True)
class Baseline:
    """A release pending since an unload (#310): the free memory each device (by uuid) must
    reach to prove it, or `error`, a failed reading, which holds until a restart.
    `unplaced` is the one device's target for listed memory no process held (#342 F2)."""

    devices: dict[str, tuple[int, int]]  # uuid -> (index, free-memory target)
    unplaced: dict[str, tuple[int, int]] = field(default_factory=dict)  # as `devices`
    error: str | None = None
    top: dict[str, int] = field(default_factory=dict)  # uuid -> free + Ollama's: F22's cap
    counted: dict[str, int] = field(default_factory=dict)  # uuid -> rise already added (#346)
    # (period, name, size_vram) of the latest listing read; None for a reading with no listing
    last: frozenset[tuple[int, str, int]] | None = None
    listed: dict[str, int] = field(default_factory=dict)  # uuid -> rise those listings carry
    # uuid -> (largest rise seen, total added to the target) of the readings with no
    # listing since the last listing: the unnamed run's own history, apart from `counted`, which
    # listed rises feed too (#375 F1)
    unnamed: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """The unplaced memory's free-memory target, summed over its devices."""
        return sum(t for _, t in self.unplaced.values())

    def merged(self, new: Baseline, devices: Devices | None = None) -> Baseline:
        """This pending release with one measured later (#306 F2) from the reading `devices`:
        an error in either stays; per device, the higher target stands, unless that reading
        doesn't show this release done by free memory alone. Then the two releases can't be
        told apart, and the new one's rise adds to this target (#342 F22, #346), up to `top`.
        A rise already added (`counted`) isn't added again when the new reading lists only
        runners the previous listing (`last`) already showed (same name, same size), so a share
        read again can't push the target out of reach. A runner that left a listing and is back
        in a later one is a new allocation, though its name and size match (#373 F1).
        A share seen with no listing is told apart by its rise only from an earlier such share on
        the same device since the last listing; the first is a new allocation (#375).
        A listing with a runner not in it adds its whole rise, though another's has the same
        size. The stacked target never falls below the new reading's own (F3)."""
        if self.error is not None or new.error is not None:
            return Baseline({}, error=self.error or new.error)
        old = _higher(self.devices, self.unplaced)
        top = {u: max(self.top.get(u, 0), new.top.get(u, 0)) for u in self.top | new.top}

        counted = dict(self.counted)
        # A listing read again counts the rise its first reading carried too (#373 F2).
        before = dict(self.counted)
        if new.last:
            for u, r in self.listed.items():
                before[u] = max(before.get(u, 0), r)
        # A reading with no listing (a share seen after the empty list) has no names to tell
        # runners apart, so only its rise tells a reread, and only of an earlier such reading:
        # the first one after a listing is a runner loaded since that read, not a listed
        # runner again (#375).
        # A runner absent from the previous listing was observed to leave, so its return is
        # new, however many listings carried it before.
        # A listing with nothing on the GPU reads no runner again: a share read with it is new.
        listed_again = new.last is not None and bool(new.last) and new.last <= (self.last or set())

        applied: dict[str, int] = {}  # uuid -> what this reading added to the target (#375)

        def stack(targets: dict[str, tuple[int, int]]) -> dict[str, tuple[int, int]]:
            out = dict(targets)
            for uuid, (index, target) in targets.items():
                got, was = (devices or {}).get(uuid), old.get(uuid, (0, 0))[1]
                if got is None:
                    continue
                rise = max(target - got[1], 0)
                if got[1] < was:
                    if new.last is not None:
                        add = max(rise - before.get(uuid, 0), 0) if listed_again else rise
                    elif uuid in self.unnamed:
                        seen, added = self.unnamed[uuid]
                        add = max(rise - added, 0) if rise > seen else 0
                    else:
                        add = rise
                    out[uuid] = (index, max(min(was + add, top[uuid]), was, target))
                    applied[uuid] = max(applied.get(uuid, 0), min(add, out[uuid][1] - was))
                elif uuid not in old:
                    # The reading sets this device's first target: its whole rise is in it, so
                    # a later growth of the same share must not count that part twice.
                    applied[uuid] = max(applied.get(uuid, 0), rise)
                # Seen either way, so read again it adds nothing (devices and unplaced
                # memory share one device's rise, so the larger of the two is kept).
                counted[uuid] = max(counted.get(uuid, 0), rise)
            return out

        return Baseline(
            _higher(self.devices, stack(new.devices)),
            _higher(self.unplaced, stack(new.unplaced)),
            top=top,
            counted=counted,
            last=self.last if new.last is None else new.last,
            unnamed=_unnamed_run(self.unnamed, new, devices, applied),
            listed={
                u: max(self.listed.get(u, 0), new.listed.get(u, 0))
                for u in self.listed | new.listed
            },
        )

    def ended(self, measured: set[str]) -> Baseline:
        """This release after a reading measured no Ollama share on the devices `measured`: the
        runners read there have gone, so a later one is a new allocation even if its name and
        size match. The targets stay; what ends is the deduplication of a rise already added,
        on those devices only, so a device the reading omits keeps its own (#373 F1, F2). The
        latest listing (`last`) stays. An estimated zero ends it too, which can only delay
        red."""
        return replace(
            self,
            counted={u: r for u, r in self.counted.items() if u not in measured},
            listed={u: r for u, r in self.listed.items() if u not in measured},
            unnamed={u: r for u, r in self.unnamed.items() if u not in measured},
        )

    def discharged(self, devices: Devices) -> bool:
        """A reading taken while models are listed shows this release done: free memory
        alone, not Ollama's share (#342 F14), at every target. A reload alone proves nothing
        (#306 F19)."""
        if self.error is not None:
            return False
        return all(
            (got := devices.get(uuid)) is not None and got[1] >= target
            for targets in (self.devices, self.unplaced)
            for uuid, (_, target) in targets.items()
        )


def _higher(
    a: dict[str, tuple[int, int]], b: dict[str, tuple[int, int]]
) -> dict[str, tuple[int, int]]:
    out = dict(a)
    for uuid, (index, target) in b.items():
        if uuid not in out or target > out[uuid][1]:
            out[uuid] = (index, target)
    return out


def gpu_baseline(
    devices: Devices | str,
    size_vram: int | None,
    models: int = 1,
    listing: frozenset[tuple[int, str, int]] = frozenset(),
) -> Baseline:
    """`_baseline` for the `listing` (period, name, size) read with it, and the rise it already
    counts, so a retry reading the same runners adds nothing (#373 F2)."""
    base = _baseline(devices, size_vram, models)
    if base.error is not None or isinstance(devices, str):
        return base
    listed = {
        u: max(t[u][1] - devices[u][1] for t in (base.devices, base.unplaced) if u in t)
        for u in base.devices.keys() | base.unplaced.keys()
    }
    return replace(base, listed=listed, last=listing)


def _baseline(devices: Devices | str, size_vram: int | None, models: int = 1) -> Baseline:
    """The release an unload is about to start, measured while its `models` (those `/api/ps`
    lists with VRAM) are listed (TD-slice-4c §2.3, #310): per device where Ollama holds
    memory, free memory plus 80% of its share. The rest of the summed `size_vram`, capped
    at the memory in use outside Ollama, is a runner that expired before the reading
    (#306 F13): all of it with two or more models (#342 F4). On one device it joins that
    device's target; on two or more no reading can place it, so the baseline fails (F2)."""
    if isinstance(devices, str):
        why = devices.removeprefix(f"{GPU_NOT_CONFIRMED}: ")
        return Baseline({}, error=f"{GPU_NOT_CONFIRMED}: {NO_BASELINE}: {why}")
    if size_vram is None:
        return Baseline({}, error=f"{GPU_NOT_CONFIRMED}: {NO_BASELINE}: size_vram unknown")
    targets = {u: (d[0], d[1] + _share(d[3])) for u, d in devices.items() if d[3] > 0}
    top = {u: d[1] + d[3] for u, d in devices.items()}
    credited = sum(d[3] for d in devices.values())
    elsewhere = sum(d[2] - d[1] - d[3] for d in devices.values())
    unseen = max(min(size_vram - (credited if models < 2 else 0), elsewhere), 0)
    if unseen == 0:
        return Baseline(targets, top=top)
    if len(devices) > 1:
        return Baseline({}, error=f"{GPU_NOT_CONFIRMED}: {_mib(unseen)} MiB {UNPLACED}")
    ((uuid, (index, free, _, used)),) = devices.items()
    top[uuid] += unseen
    return Baseline(targets, {uuid: (index, free + _share(used) + _share(unseen))}, top=top)


def gpu_recovered(base: Baseline, devices: Devices) -> str | None:
    """Why a reading after the empty list, with no Ollama share left on it (`gpu_held`),
    does not show the pending release back, or None when it does: each device at its
    free-memory targets. Ollama's share after the list empties is
    no evidence alone: its runner has exited, so it reads 0 while the driver is still
    freeing the memory (#306 F13)."""
    for uuid, (index, target) in base.devices.items():
        got = devices.get(uuid)
        if got is None:
            return f"{GPU_NOT_CONFIRMED}: device {index} not measured"
        if got[1] < target:
            return (
                f"{GPU_NOT_CONFIRMED}: {_mib(target - got[1])} MiB not yet back on device {index}"
            )
    for uuid, (index, target) in base.unplaced.items():
        got = devices.get(uuid)
        if got is None:
            # The device the listed memory was on is gone from the reading (#342 F2).
            return f"{GPU_NOT_CONFIRMED}: device {index} not measured"
        if got[1] < target:
            # Inconclusive, not a known shortfall: the memory may be back and taken by
            # another program (#342 F4).
            return f"{GPU_NOT_CONFIRMED}: {_mib(target - got[1])} MiB {UNATTRIBUTED}"
    return None


def gpu_allocated(devices: Devices) -> Baseline:
    """A new allocation a reading after the empty list shows (#342 F11): Ollama's share on a
    device there is a runner loaded since, which may exit before the next listing with its
    memory still held. Each such device must get free memory plus 80% of it back."""
    base = gpu_baseline(devices, 0)
    return Baseline(base.devices, top=base.top)


def gpu_seen(doc: dict[str, object]) -> Devices | None:
    """What an NVIDIA reading after the empty list that can't prove a release shows Ollama
    holding (#342 F11), for `gpu_allocated`: the devices it attributes, read one by one so
    one it can't attribute hides no other's allocation and sets nothing, as in a transition
    (TD-slice-4c §2.3's Decided). None for a reading with no device figures."""
    devices = doc.get("devices")
    if doc.get("transition") or not isinstance(devices, list):
        return None
    seen: Devices = {}
    for d in devices:
        one = _read_devices({"devices": [d]}, estimate=True)
        # Unattributed, not fully measured, or over its total, which no device can hold
        # (`_read_devices` rejects it alone, #364): no target, so an impossible reading
        # saves none (#344).
        if not isinstance(one, str):
            seen.update(one)
    return seen


def _still_listed(
    last: frozenset[tuple[int, str, int]] | None,
    period: int,
    entries: frozenset[tuple[str, int]],
) -> frozenset[tuple[int, str, int]]:
    """What the pending release's latest listing keeps after a listing of `entries` that no
    reading measured: the runners it already had and that are still listed, so one it lacks has
    been seen to leave, and one it newly names hasn't had its rise counted (#374, #377). Only
    an entry giving the same name and size shows a runner is still listed: one of unknown size
    may be its replacement, so it keeps nothing (#650 F1)."""
    return frozenset(e for e in last or () if e[0] == period and (e[1], e[2]) in entries)


class UnloadError(Exception):
    """An unload or a `/api/ps` read failed, or a model stayed listed past
    `UNLOAD_CONFIRM_S` (TD-slice-4c §2.3). Its text is the light's `unload failed: <error>`."""


class UnloadRejected(UnloadError):
    """Ollama answered an unload with a 4xx: the request was refused, so no release began
    (#342 F5)."""


def _unload_error(e: Exception) -> str:
    """The light's text for a failure: an `UnloadError`'s own, or for anything unexpected
    its type only, so the worker survives it and names no host or path (F1)."""
    return str(e) if isinstance(e, UnloadError) else f"unexpected {type(e).__name__}"


@dataclass(frozen=True)
class Light:
    """The traffic light (TD-slice-4c §2.3, #133): derived on every read, never stored."""

    light: str  # green, yellow or red
    reason: str | None
    cleared_at: str | None


@dataclass
class _Unload:
    """The unloader's last result for one offline period."""

    period: int
    cleared_at: str | None = None  # set while red
    error: str | None = None  # the current failure, if any


class AdminSwitch:
    def __init__(
        self,
        directory: Path,
        *,
        test_mode: bool = False,
        fs: st.Fs = st.REAL_FS,
        platform: str = sys.platform,
        wall: Callable[[], float] = time.time,
        load: Callable[..., st.AdminState | st.Lost] = st.load,
        gate: Gate | None = None,
        ollama: httpx.AsyncClient | None = None,
        capacity: CapacitySampler | None = None,
        recheck_s: float = UNLOAD_RECHECK_S,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    ) -> None:
        self._dir = directory
        self._test_mode = test_mode
        self._fs = fs
        self._platform = platform
        self._wall = wall
        self._load = load
        self._lock = anyio.Lock()
        self._state: st.AdminState | None = None
        self._persisted = False
        # The light and the unloader (TD-slice-4c §2.3); the gate, the client and the capacity
        # sampler join in the lifespan, so a switch built without them reports no light and
        # runs no unloader. Without a sampler (a unit test's switch) no GPU reading is taken.
        self.gate = gate
        self.ollama = ollama
        self.capacity = capacity
        self.unified_memory = platform == "darwin"  # no discrete GPU to wait for (#306 F21)
        # The operator set SERIATIM_NODE_CAPACITY_PROBE=cpu-only: their declaration that the
        # node has no GPU, so there is nothing to wait for (#313, #317 F2); the lifespan sets it.
        self.no_gpu = False
        self.recheck_s = recheck_s
        self._clock = clock
        self._sleep = sleep
        self._period = 0
        self._unload: _Unload | None = None
        self._wake = anyio.Event()
        self._pass: anyio.CancelScope | None = None
        self._logged_error: str | None = None
        self._confirm_by: float | None = None  # the confirmation window's end, while open
        # The GPU release pending since an unload (#310): kept across passes and offline
        # periods until a reading proves it, and the offline period whose listing it last
        # measured: red needs one of the current period (#342 F1, F10).
        self._pending: Baseline | None = None
        self._measured_in: int | None = None
        self._ps_vram: int | None = None  # the last `/api/ps` read's summed size_vram
        self._ps_models = 0  # how many models it listed with VRAM (#342 F4)
        # The last read's (name, size_vram) entries (#342 F13), None when a size is missing.
        self._ps_listing: frozenset[tuple[str, int]] | None = None
        # The same read's entries of known size, so one unknown size hides no other entry
        # (#378).
        self._ps_entries: frozenset[tuple[str, int]] = frozenset()
        self._measuring: anyio.CancelScope | None = None  # a confirmation read's measurement

    # --- reads (synchronous, on the event loop) ----------------------------------------------

    @property
    def state(self) -> st.AdminState:
        if self._state is None:
            raise RuntimeError("AdminSwitch.start() has not run")
        return self._state

    @property
    def started(self) -> bool:
        return self._state is not None

    @property
    def offline(self) -> bool:
        """Read by the proxy's synchronous refusal step (TD §3)."""
        return self.state.offline

    @property
    def persisted(self) -> bool:
        return self._persisted

    # --- startup --------------------------------------------------------------------------------

    def start(self) -> None:
        """Read the file, before the first admission (TD §3). Lost or unreadable state fails
        closed: offline, a new epoch, revision 0, in memory only (REQ-19a)."""
        loaded = self._load(self._dir, test_mode=self._test_mode, platform=self._platform)
        if isinstance(loaded, st.Lost):
            self._state = st.AdminState(
                offline=True,
                reason=loaded.reason,
                since=_rfc3339(self._wall()),
                changed_by=None,
                epoch=st.new_epoch(),
                revision=0,
            )
            self._persisted = False
            log.error(
                "admin state lost (%s: %s); the node starts offline in a new epoch until an "
                "explicit offline or online call",
                loaded.reason,
                loaded.detail,
            )
            return
        self._state = loaded
        self._persisted = True
        # Decided: only after a good read, because a directory that failed the ownership
        # check is not ours to change.
        st.remove_stale(self._dir, self._fs)

    # --- changes --------------------------------------------------------------------------------

    async def set_offline(self, reason: str | None, key_id: str | None) -> Result:
        """`ValueError` for a reason REQ-19a's rule refuses (the route answers 400 before
        calling), so a state this writes is always one the next start can read."""
        if (problem := st.reason_problem(reason)) is not None:
            raise ValueError(problem)
        async with self._lock:
            cur = self.state
            if cur.offline:
                if self._persisted and cur.reason == reason and cur.changed_by == key_id:
                    return Result(cur, changed=False, light=self.light())
                # Keeps `since` (REQ-19a), after a fail-closed start too: the node has been
                # offline since it started.
                new = replace(cur, reason=reason, changed_by=key_id, revision=cur.revision + 1)
            else:
                new = st.AdminState(
                    offline=True,
                    reason=reason,
                    since=_rfc3339(self._wall()),
                    changed_by=key_id,
                    epoch=cur.epoch,
                    revision=cur.revision + 1,
                )
            return await self._commit(cur, new)

    async def set_online(self, key_id: str | None) -> Result:
        async with self._lock:
            cur = self.state
            if not cur.offline and self._persisted:
                return Result(cur, changed=False, light=self.light())
            new = st.AdminState(
                offline=False,
                reason=None,
                since=_rfc3339(self._wall()),
                changed_by=key_id,
                epoch=cur.epoch,
                revision=cur.revision + 1,  # 1 after a fail-closed start (REQ-19a)
            )
            return await self._commit(cur, new)

    async def _commit(self, cur: st.AdminState, new: st.AdminState) -> Result:
        """Persist in a worker thread, then publish, shielded from cancellation (REQ-19a,
        "One commit point"). Called with the admin lock held, which stays held until the
        publish: the anyio shield keeps a cancel scope's cancellation off this task, and
        `_to_completion` keeps a direct `Task.cancel()` from unwinding the lock early."""
        with anyio.CancelScope(shield=True):
            result = await _to_completion(self._persist_and_publish(cur, new))
        return result

    async def _persist_and_publish(self, cur: st.AdminState, new: st.AdminState) -> Result:
        written = await anyio.to_thread.run_sync(self._write, new)
        if isinstance(written, st.FailedBefore):
            if written.disk_changed:
                self._persisted = False  # the file may no longer match memory: a call rewrites
            log.error("admin state not changed: %s", written.error)
            return Result(cur, changed=False, light=self.light(), error=written.error)
        if isinstance(written, st.FailedAfter) and not written.written:
            # In memory only, so a new epoch at revision 0, as a fail-closed start has
            # (#243 F9): kept in the file's epoch, the next start could read a lower revision
            # of that epoch, which the gateway ignores (REQ-42a), and keep the stale offline.
            # A new epoch makes whatever the next start reads a different epoch, which the
            # gateway reconciles. Decided (#243 F9); reply to overrule.
            new = replace(new, epoch=st.new_epoch(), revision=0)
        # The commit point: one synchronous step, no await between it and the return.
        self._state = new
        self._persisted = isinstance(written, st.Written)
        self._period_changed(cur, new)
        light = self.light()  # no await since the publish: the unloader has not run (F8)
        # Every change is logged at WARNING (REQ-19a), a published one after FailedAfter too.
        log.warning(
            "admin state: offline=%s reason=%r by key %s (was offline=%s reason=%r by key %s; "
            "epoch %s revision %d, was epoch %s revision %d)",
            new.offline,
            new.reason,
            new.changed_by,
            cur.offline,
            cur.reason,
            cur.changed_by,
            new.epoch,
            new.revision,
            cur.epoch,
            cur.revision,
        )
        if isinstance(written, st.FailedAfter) and not written.written:
            log.error(
                "admin state changed to offline=%s in memory only, not persisted: %s",
                new.offline,
                written.error,
            )
            return Result(new, changed=True, light=light, error=written.error)
        if isinstance(written, st.FailedAfter):
            log.error(
                "admin state changed to offline=%s but may not survive a power loss: %s",
                new.offline,
                written.error,
            )
            return Result(new, changed=True, light=light, error=written.error)
        return Result(new, changed=True, light=light)

    # --- the traffic light and the unloader (TD-slice-4c §2.3, #133) --------------------------

    def _period_changed(self, cur: st.AdminState, new: st.AdminState) -> None:
        """Called at the commit point. Going offline starts a new period, so a red from an
        earlier one is never shown; going online cancels the pass in progress."""
        if new.offline == cur.offline:
            return
        # A failure logged in the period that ends is cleared with it, so the next period's
        # first failure is logged again and no period logs a recovery it never needed (F2).
        if self._logged_error is not None:
            log.info(
                "unload error cleared: the node went %s", "offline" if new.offline else "online"
            )
            self._logged_error = None
        self._unload = None
        # The confirmation window belongs to its period (#306 F11): a read of the old one still
        # unwinding never lends its deadline to the new period's light.
        self._confirm_by = None
        if new.offline:
            self._period += 1
            self._wake.set()
        elif self._pass is not None:
            self._pass.cancel()
            if self._measuring is not None:
                self._measuring.cancel()  # shielded from the pass's scope (#342 round 2 F6)

    def light(self) -> Light:
        """Green online; red once offline, every slot free, a `/api/ps` read of this period
        listed nothing after its unloads and the GPU was then confirmed free (#306 F13): a
        GPU reading after it showing the memory free, or no reading on macOS or with
        `cpu-only` (#313, #317 F2); yellow otherwise, with its reason: a failure recorded
        earlier in this period stands until the next pass records its own (#317 F1)."""
        if not self.state.offline:
            return Light("green", None, None)
        gate = self.gate
        if gate is not None and not gate.quiet():
            return Light("yellow", JOBS_FINISHING, None)
        if self._confirm_by is not None and self._clock() >= self._confirm_by:
            # The window has closed while its last read is still out (#306 F5).
            return Light("yellow", f"unload failed: {NOT_CONFIRMED}", None)
        result = self._unload if self._unload and self._unload.period == self._period else None
        if result is not None and result.error is not None:
            return Light("yellow", f"unload failed: {result.error}", None)
        if gate is not None and gate.any_stuck():
            # Decided (TD §2.3): never red with a stuck slot, though the models are unloaded.
            return Light("yellow", SLOT_STUCK, None)
        if result is not None and result.cleared_at is not None:
            return Light("red", None, result.cleared_at)
        return Light("yellow", UNLOADING_MODELS, None)

    def red_mark(self) -> object | None:
        """The red the unloader holds now, to hand back to `saw_models`, or None if it holds
        none (#314). Status takes it before its `/api/ps` read."""
        result = self._unload
        return result if result is not None and result.cleared_at is not None else None

    def saw_models(self, mark: object) -> None:
        """Status's own `/api/ps` read, begun under the red `mark` (`red_mark`), listed a
        model (#314): a local client loaded one before the re-check. The light turns yellow
        `unloading models` and stays so until the re-check has unloaded and confirmed again
        (an empty read and the GPU confirmed free, then a new `cleared_at`), though the client drops
        the model meanwhile. Status sends no unload itself. Any other red (a later one, or
        one of another period) is left alone: the read may predate it."""
        if self._unload is mark:
            self._unload = None

    def _record(self, period: int, *, error: str | None = None, cleared: bool = False) -> None:
        """Keep a result of the current period only; log a failure once, and its clearing."""
        if period != self._period or not self.state.offline:
            return
        self._unload = _Unload(
            period, cleared_at=_rfc3339(self._wall()) if cleared else None, error=error
        )
        if error is not None and error != self._logged_error:
            log.warning("unload failed: %s", error)
        elif error is None and self._logged_error is not None:
            log.info("unload recovered: models unloaded")
        self._logged_error = error

    async def run_unloader(self) -> None:
        """Runs for the process's life, in the app's task group (TD §2.3)."""
        while True:
            wake = anyio.Event()
            self._wake = wake
            if not self.state.offline:
                await wake.wait()
                continue
            period = self._period
            with anyio.CancelScope() as scope:
                self._pass = scope
                try:
                    await self._offline_pass(period)
                finally:
                    self._pass = None
            # Only `online` cancels this scope; a shutdown's cancel passes through it.

    async def _offline_pass(self, period: int) -> None:
        delay = QUIET_POLL_S
        failed = False
        while True:
            gate = self.gate
            while gate is not None and not gate.quiet():
                await self._sleep(QUIET_POLL_S)
            if failed:
                # Every failed call waits before the next, a red re-check's too (#306 F6).
                await self._sleep(delay)
                delay = min(delay * 2, self.recheck_s)
            try:
                await self._unload_all()
            except Exception as e:  # noqa: BLE001 - the worker must outlive any failure (F1)
                self._record(period, error=_unload_error(e))
                failed = True
                continue
            failed = False
            delay = QUIET_POLL_S
            self._record(period, cleared=True)
            # Red: re-check; anything loaded since turns the light yellow and unloads again.
            while True:
                await self._sleep(self.recheck_s)
                try:
                    listed = await self._ps()
                except Exception as e:  # noqa: BLE001 - as above
                    self._record(period, error=_unload_error(e))
                    failed = True
                    break
                # Status's own read may have listed a model since red (#314, `saw_models`):
                # the light is already yellow, so unload and confirm again, though this read
                # lists nothing; a new red needs its own empty read and GPU confirmation.
                if listed or self._unload is None:
                    if period == self._period:
                        self._unload = None  # yellow, unloading models
                    if listed:
                        # Measured here, though the model may leave before the next read
                        # (#306 F2); loaded while offline, as in confirmation (#342 F10).
                        self._hold(await self._measure_in_window())
                    break

    async def _unload_all(self) -> None:
        # Every listed model is tried, so one that keeps failing never keeps another loaded;
        # the first failure is the one reported (#306 F3).
        first: UnloadError | None = None
        names = await self._ps()
        base = None
        if names:
            base = await self._note_listed()
        else:
            # An empty list is a departure wherever it is read, a pass's first too (#374).
            self._note_departure()
        started = False
        try:
            for name in names:
                # Counted as started once sent: going online cancels the pass mid-request,
                # and the release may have begun (self-review 1).
                was, started = started, True
                try:
                    await self._unload_one(name)
                except UnloadError as e:
                    # Only Ollama's 4xx answer shows the unload never started (#342 F5); a
                    # 5xx, a timeout or a lost connection may have begun the release.
                    if isinstance(e, UnloadRejected):
                        started = was
                    first = first or e
        finally:
            # A good baseline is kept whatever the unloads did: a refused model may still
            # expire on its own (self-review 2), and the next listed reading discharges it.
            # A failed one only once an unload may have started (#342 F5).
            if base is not None and (started or base.error is None):
                self._hold(base)
            elif base is not None:
                self._note_unmeasured()  # its listing was read all the same
        if first is not None:
            raise first
        # The confirmation window bounds its reads and sleeps together (#306 F5): a read still
        # out when it closes is cut off, an answer after it is not a confirmation, and the
        # light reports the failure from the deadline on, whatever is still pending.
        # An empty list is confirmed by a GPU reading taken after it (#306 F13), in the same
        # window: until one shows the memory free, the list is read again and so is the GPU.
        # On macOS, or with `cpu-only`, `_gpu_free` takes no reading (#313, #317 F2).
        deadline = self._clock() + UNLOAD_CONFIRM_S
        self._confirm_by = deadline
        # The most recent listing, if a measurement covered it: an unmeasured one is no
        # reference, so the next read of the same runners measures them (#377).
        last = None if base is None else self._ps_listing
        emptied = False  # an empty read in this window since the last measurement
        listed: list[str] = []
        held: str | None = None
        try:
            with anyio.move_on_after(max(deadline - self._clock(), 0.0)) as window:
                while self._clock() < deadline:
                    held = None
                    listed = await self._ps()
                    if listed:
                        now = self._ps_listing
                        covered = now
                        if emptied or now is None or last is None or not now <= last:
                            # An entry the last listing lacked (#342 F3, F13): measured and
                            # kept at once, since it isn't unloaded here, a late answer too
                            # (F17).
                            measured = await self._measure_in_window()
                            self._hold(measured)
                            if measured is None:
                                covered = None
                        else:
                            self._note_departure()
                        # Every listing is the next one's reference, one that shrank too, so
                        # a model back after leaving it is measured again (#342 F15).
                        last, emptied = covered, False
                    if self._clock() >= deadline:
                        break
                    if not listed:
                        emptied = True
                        # An empty list is a departure for named runners whatever the GPU
                        # probe after it shows, so one back later is a new allocation
                        # (#373 F1).
                        self._note_departure()
                        held = await self._gpu_free()
                        if self._clock() >= deadline:
                            held = None  # a reading after the window confirms nothing
                            break
                        if held is None:
                            # Proved: nothing left to wait for, and the next red needs a
                            # release measured after this one (#342 F19).
                            self._pending = None
                            self._measured_in = None
                            return
                        if any(m in held for m in FINAL):
                            # No later reading can prove it: fail now, so the GPU isn't
                            # probed each second through the window (self-review 3).
                            raise UnloadError(held)
                    await self._sleep(min(QUIET_POLL_S, deadline - self._clock()))
        finally:
            self._confirm_by = None
        if window.cancelled_caught:
            # Cut off: an earlier read's list is no longer known to hold (self-review). A GPU
            # reading stands only if the cut came in the sleep after it (`held` is reset
            # before each read).
            raise UnloadError(held or NOT_CONFIRMED)
        if listed:
            raise UnloadError(f"still loaded after {UNLOAD_CONFIRM_S:g} s: {', '.join(listed)}")
        raise UnloadError(held or NOT_CONFIRMED)

    async def _fresh(self) -> dict[str, object]:
        """A capacity measurement started now (`fresh()`, never a cached one)."""
        assert self.capacity is not None
        try:
            return await self.capacity.fresh()
        except Exception as e:  # noqa: BLE001 - no evidence, never a crash (F1)
            return {"source": "unavailable", "error": f"capacity probe failed: {type(e).__name__}"}

    def _measures(self) -> bool:
        """Whether GPU readings are taken: never on macOS's unified memory, so a failed Apple
        budget read can't hold the light (#306 F21), nor on a node the operator declared to
        have no GPU (`no_gpu`, #313), nor without a sampler."""
        return self.capacity is not None and not self.unified_memory and not self.no_gpu

    async def _note_listed(self) -> Baseline | None:
        """A read listed models: before their unload, measure the release it will start
        (#310) and return the pending release, for `_hold`: this one if the reading shows the
        pending one done by free memory alone (#342 F14), else both merged, so no unload sent,
        reload or other runner's share discharges an earlier one (#306 F2, F19). A good one
        with a target marks this offline period measured (`_gpu_free`). Cut off by going
        online before the unloads, it keeps nothing: none was sent (#342 F10). None when
        nothing is measured: no sampler, a source with no release to prove, or a failed
        baseline pending, which only a restart clears (#342 F9)."""
        if not self._measures():
            return None
        pending = self._pending
        if pending is not None and pending.error is not None:
            return None
        size_vram, models, period = self._ps_vram, self._ps_models, self._period
        for attempt in range(BASELINE_TRIES):
            if attempt:
                await self._sleep(QUIET_POLL_S)
            doc = await self._fresh()
            source = doc.get("source")
            if source != "nvidia-smi" and source != "unavailable":
                # No release to prove: `gpu_held` judges these sources alone. The listing was
                # read all the same, so it ends the unnamed run (#375 F1), and a runner it
                # lacks has been seen to leave (#375 F1b).
                self._note_unmeasured()
                return None
            devices = (
                _read_devices(doc, estimate=True)
                if source == "nvidia-smi"
                else str(doc.get("error"))
            )
            if not isinstance(devices, str):
                break
        # Listings are tagged with their offline period: a runner loaded again after going
        # online is a new one, though its name and size match (#373 F2).
        listing = frozenset((period, *e) for e in self._ps_listing or () if e[1] > 0)
        base = gpu_baseline(devices, size_vram, models, listing)
        if base.error is None and (base.devices or base.unplaced):
            # Only a release with something to wait for counts: a CPU-only model's measured
            # nothing, and flat readings after it prove no more than after an empty list.
            self._measured_in = period
        if pending is None or (not isinstance(devices, str) and pending.discharged(devices)):
            return base
        return pending.merged(base, None if isinstance(devices, str) else devices)

    def _note_unmeasured(self) -> None:
        """A listing that named models and set no target: it ends the unnamed run (#375 F1) and
        is a departure for any runner it lacks."""
        pending = self._pending
        if pending is not None and pending.error is None:
            seen = _still_listed(pending.last, self._period, self._ps_entries)
            self._pending = replace(pending, unnamed={}, last=seen)

    def _note_departure(self) -> None:
        """A listing read but not measured (an empty one, or one with nothing new): a runner the
        pending release's latest listing had and this one lacks has been seen to leave, and its
        return is a new allocation (#373 F1)."""
        pending = self._pending
        if pending is not None and pending.error is None:
            seen = _still_listed(pending.last, self._period, self._ps_entries)
            self._pending = replace(pending, last=seen)

    async def _measure_in_window(self) -> Baseline | None:
        """`_note_listed` for a model listed during confirmation or at the red re-check,
        shielded from the window's end (#342 round 2 F6), so a release seen is measured; the
        window then reports its failure. Going online cancels it (`_period_changed`), and the
        release stays unproved until a restart (#342 F10): the model was loaded while offline,
        and seen, and no later reading can name its device."""
        with anyio.CancelScope(shield=True) as scope:
            self._measuring = scope
            try:
                return await self._note_listed()
            finally:
                self._measuring = None
        return Baseline({}, error=f"{GPU_NOT_CONFIRMED}: {UNMEASURED}")

    def _hold(self, base: Baseline | None) -> None:
        if base is not None:
            self._pending = base

    async def _gpu_free(self) -> str | None:
        """After the empty list, a fresh reading judged by `gpu_held`, then, on NVIDIA, by
        `gpu_recovered` against the pending release (#310). With a failed baseline, or no
        release measured in this offline period (ruling A on #133; #342 F1, F10), it proves
        nothing. A share Ollama holds now is a runner loaded since the empty list, whose
        release joins the pending one (#342 F11, F22). None when no reading is taken."""
        if not self._measures():
            return None
        base = self._pending
        if base is not None and base.error is not None:
            return base.error
        doc = await self._fresh()
        held = gpu_held(doc)
        if held is None:
            return None
        if isinstance(held, str):
            if doc.get("source") == "nvidia-smi" and (seen := gpu_seen(doc)) is not None:
                # Kept with no release pending too (#342 F11): the runner may exit before
                # the next listing, its memory still held, while another's release is proved.
                # A device measured with no share ends its own deduplication, though another
                # still shows one (#373 F1).
                if base is not None:
                    zero = {u for u, (_, _, _, used) in seen.items() if used == 0}
                    base = base.ended(zero)
                self._pending = (base or Baseline({})).merged(gpu_allocated(seen), seen)
            return held
        if base is not None:
            # No share on any device measured: the runners read there have gone, so a later one
            # is a new allocation even if its name and size match. The targets stay; what ends
            # is the deduplication of a rise already added, on the devices read (#373 F1, F2).
            base = base.ended(set(held))
            self._pending = base
        if base is None or self._measured_in != self._period:
            return f"{GPU_NOT_CONFIRMED}: {NO_RELEASE}"
        return gpu_recovered(base, held)

    async def _call(self, method: str, path: str, body: dict[str, object] | None) -> httpx.Response:
        """One of the sidecar's own calls, bounded as a whole by `UNLOAD_TIMEOUT_S` (httpx's timeout
        bounds each phase only) and its body by `BODY_LIMIT` (F4). It asks for the identity
        encoding, as status's read does, and refuses any other unread: decoding one could
        allocate far past the limit before it is checked (#306 F4)."""
        client = self.ollama
        assert client is not None
        try:
            with anyio.fail_after(UNLOAD_TIMEOUT_S):
                async with client.stream(method, path, json=body, headers=IDENTITY) as resp:
                    encoding = resp.headers.get("content-encoding", "identity").strip().lower()
                    if encoding != "identity":
                        raise UnloadError(f"{method} {path}: refused Content-Encoding")
                    content = bytearray()
                    async for chunk in resp.aiter_bytes():  # identity: the bytes as sent, undecoded
                        content += chunk
                        if len(content) > BODY_LIMIT:
                            raise UnloadError(f"{method} {path}: body over {BODY_LIMIT} bytes")
        except TimeoutError as e:
            raise UnloadError(f"{method} {path}: no answer within {UNLOAD_TIMEOUT_S:g} s") from e
        except httpx.HTTPError as e:
            raise UnloadError(f"{method} {path}: {type(e).__name__}") from e
        return httpx.Response(resp.status_code, content=bytes(content))

    async def _ps(self) -> list[str]:
        if self.ollama is None:
            return []
        resp = await self._call("GET", "/api/ps", None)
        if resp.status_code != 200:
            raise UnloadError(f"GET /api/ps: HTTP {resp.status_code}")
        # Status's own parser (#306 F10): UTF-8 only, no BOM, and nothing the outgoing JSON
        # couldn't encode, so a body status calls unreadable never turns the light red and
        # every name read can be sent back in an unload request.
        try:
            models = status_json(resp)["models"]  # type: ignore[index]  # None: TypeError
            # Only a list of entries each naming a model is read: any other shape, an empty
            # one included, leaves what is loaded unknown, so never red (#306 F1).
            if not isinstance(models, list):
                raise TypeError("models is not a list")
            names = [m["name"] for m in models]
            if not all(isinstance(n, str) and n for n in names):
                raise TypeError("a model's name is not a string")
            # The release a baseline waits for in total (#310); unknown unless every entry
            # gives it as a count.
            vram = [m.get("size_vram") for m in models]
            known = all(_count(v) for v in vram)
            self._ps_vram = sum(vram) if known else None
            self._ps_models = sum(1 for v in vram if not _count(v) or v > 0)
            self._ps_listing = frozenset(zip(names, vram, strict=True)) if known else None
            self._ps_entries = frozenset(
                (n, v) for n, v in zip(names, vram, strict=True) if _count(v)
            )
            return names
        except (ValueError, KeyError, TypeError, RecursionError) as e:  # nesting too: #209
            raise UnloadError("GET /api/ps: unreadable body") from e

    async def _unload_one(self, name: str) -> None:
        """The sidecar's own request, not a client's: no gate, no slot, no access line. Each
        request is logged with its route (F9). `/api/generate` unloads an embedding model
        too on the supported build (the PPE's capture, #306 F2), so there is no second form:
        `/api/embed` schedules a runner first and could load a model that has gone."""
        path = "/api/generate"
        try:
            resp = await self._call("POST", path, {"model": name, "keep_alive": 0})
        except UnloadError as e:
            log.info("unload model=%s path=%s result=%s", name, path, e)
            raise UnloadError(f"{e} for {name}") from e
        log.info("unload model=%s path=%s result=%d", name, path, resp.status_code)
        if not 200 <= resp.status_code < 300:
            error = UnloadRejected if 400 <= resp.status_code < 500 else UnloadError
            raise error(f"POST {path} for {name}: HTTP {resp.status_code}")

    def _write(self, new: st.AdminState) -> st.WriteResult:
        # The startup's ownership check again (#237 F1): a directory it refuses is never
        # written. `online` fails (500) and the node stays as it is, so the switch never
        # reports a recovery the next start would undo. `offline` is published in memory,
        # not persisted, and still answers 500, so an emergency `offline` takes effect. A
        # start while the directory stays refused is offline anyway; once it is put right,
        # whatever file is there is read, which may be the old one, so the error tells the
        # operator to re-send `offline` before any restart. Decided (#237); reply to overrule.
        #
        # The check runs before the write and again after it (#243 F1), so a directory whose
        # owner or mode changes while the write is under way is caught too: what is reported
        # as written was written into a directory that passed once the file was in place. On
        # POSIX the second check opens the directory once and judges it, and the file in it,
        # through that handle (`landed_problem`), so a directory replaced by another valid
        # one during the write is refused too: the file the next start reads must hold
        # exactly what was written. A change after that is one the next start meets, as
        # any later change is. A missing
        # directory is never looked up twice: production reports it here (the install step
        # recreates it), and test mode's `write_atomic` creates it (0700), which the second
        # check then covers. A directory found and then gone before the rename (between
        # this lookup and the next, or after a failed write) is absence too, in either
        # mode: `NO_DIRECTORY`, live state unchanged (#243 F17). A directory that can't be
        # looked up at all (a parent denying traversal) is refused, not taken for a missing
        # one (#243 F2).
        missing = st.directory_missing(self._dir)
        if missing is True and not self._test_mode:
            return st.FailedBefore(st.NO_DIRECTORY)
        if missing is False:
            refused = self._refused(new, written=False)
            if refused is not None:
                return refused
        elif missing is not True:
            return self._refusal(new, missing, written=False)
        result = st.write_atomic(
            self._dir, new, create_dir=self._test_mode, fs=self._fs, platform=self._platform
        )
        if isinstance(result, st.FailedBefore):
            # A write that failed before the rename, into a directory refused since the
            # first check, is the refusal (#243 F4): an emergency `offline` is still
            # published in memory. A directory gone by then answers `NO_DIRECTORY` with the
            # write's error kept (#243 F17), and live state stays as it was; an ordinary
            # failure in a directory that passes keeps the write's own error.
            return self._refused(new, written=False, cause=result.error) or result
        # A late refusal keeps a failed directory fsync's own error too (#243 F12).
        cause = result.error if isinstance(result, st.FailedAfter) else None
        return self._refused(new, written=True, cause=cause) or result

    def _refused(
        self, new: st.AdminState, *, written: bool, cause: str | None = None
    ) -> st.FailedBefore | st.FailedAfter | None:
        """The refusal if the directory is refused now, else None. `cause` is a failed
        write's own error, kept in the refusal so it isn't lost (#243 F4, F12)."""
        refused = self._refused_now(new, written=written)
        if refused is None or cause is None:
            return refused
        return replace(refused, error=f"{refused.error} (the write also failed: {cause})")

    def _refused_now(
        self, new: st.AdminState, *, written: bool
    ) -> st.FailedBefore | st.FailedAfter | None:
        missing = st.directory_missing(self._dir)
        problem: str | st.Absent | None
        if isinstance(missing, str):
            problem = missing
        elif missing:
            problem = st.GONE
        elif written and self._platform != "win32":
            # After the write, judge the directory the path names now, and the file in it,
            # through one handle (#243 F1): a replaced directory passes a path check alone.
            problem = st.landed_problem(self._dir, st.encode(new), self._test_mode)
        else:
            # Gone by the ownership lookup is `GONE` too (#243 F17, round 10).
            problem = st.directory_problem(self._dir, self._test_mode, platform=self._platform)
        if problem is st.GONE:
            if not written:
                # Gone before the rename (#243 F17): absence, not a refusal, as at the first
                # lookup, so the live state stays as it was whichever lookup saw it go.
                return st.FailedBefore(st.NO_DIRECTORY)
            problem = "the directory is gone"
        return None if problem is None else self._refusal(new, problem, written=written)

    def _refusal(
        self, new: st.AdminState, problem: str, *, written: bool
    ) -> st.FailedBefore | st.FailedAfter:
        error = f"state directory refused: {problem}"
        if not new.offline:
            if written:
                error += "; the file there may now say online, but the node stays as it was"
            return st.FailedBefore(error, disk_changed=written)
        # After the write the file may hold the offline too, but a refused directory is no
        # record to rely on: it counts as in memory only, and the next call writes again.
        return st.FailedAfter(
            f"{error}; offline is in memory only: put the directory right, then re-send "
            "offline before any restart",
            written=False,
        )
