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
from dataclasses import dataclass, replace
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
# The re-check while red, and the retry delay's cap: a constant here, the setting
# `SERIATIM_NODE_UNLOAD_RECHECK_S` in its own PR after #306 (pr-size).
UNLOAD_RECHECK_S = 30.0

JOBS_FINISHING = "jobs finishing"
SLOT_STUCK = "slot stuck"
UNLOADING_MODELS = "unloading models"
NOT_CONFIRMED = f"not confirmed within {UNLOAD_CONFIRM_S:g} s"


BODY_LIMIT = 1 << 20  # as status's `/api/ps` read (TD-slice-4a Q13)
IDENTITY = {"Accept-Encoding": "identity"}  # as status's read; any other is refused (#306 F4)


GPU_NOT_CONFIRMED = "GPU memory not confirmed free"
# The pinned build's own recovery rule (`waitForVRAMRecovery`): a device's free memory has
# risen by 80% of what the unloaded runner held (TD-slice-4c §2.3, #306 F13).
RECOVERED_SHARE = (4, 5)


def _nvidia_problem(doc: dict[str, object]) -> str | None:
    """Why an NVIDIA capacity document can't be judged (a failed or timed-out probe, another
    source, a transition, no device), or None."""
    source = doc.get("source")
    if source == "unavailable":
        return f"{GPU_NOT_CONFIRMED}: {doc.get('error')}"
    if source != "nvidia-smi":
        return f"{GPU_NOT_CONFIRMED}: capacity source {source!r}"
    if doc.get("transition"):
        return f"{GPU_NOT_CONFIRMED}: GPU memory changing"
    devices = doc.get("devices")
    if not isinstance(devices, list) or not devices:
        return f"{GPU_NOT_CONFIRMED}: no device measured"
    return None


def _devices(doc: dict[str, object]) -> list[dict[str, Any]]:
    return doc["devices"]  # type: ignore[return-value]  # checked by _nvidia_problem


def gpu_held(doc: dict[str, object]) -> str | None:
    """Why a capacity document does not show the GPU free of Ollama's memory, or None when it
    does: the rule with no baseline pending, so no unload of ours is in flight (TD-slice-4c
    §2.3, #306 F13). An NVIDIA node needs every device measured with Ollama's own share
    (`free_plus_ollama`) at 0 bytes. Apple's unified memory and a
    node with no GPU probe have nothing to wait for. Anything else is no evidence."""
    if doc.get("source") in ("apple-metal", "none"):
        return None
    if (problem := _nvidia_problem(doc)) is not None:
        return problem
    for d in _devices(doc):
        used = d.get("ollama_used_bytes")
        if d.get("basis") != "free_plus_ollama" or not isinstance(used, int):
            return f"{GPU_NOT_CONFIRMED}: Ollama's share of device {d.get('index')} unknown"
        if used > 0:
            mib = -(-used // MIB)
            return f"{GPU_NOT_CONFIRMED}: Ollama holds {mib} MiB on device {d.get('index')}"
    return None


@dataclass(frozen=True)
class Baseline:
    """A GPU reading taken before the unloads (#306 F13): per device (by `uuid`), its index,
    free memory and Ollama's share. `devices` None: nothing to wait for (Apple's unified
    memory, no GPU probe). `error`: no usable reading, so no release can be proved. `names`:
    the models listed when it was taken."""

    devices: dict[str, tuple[int, int, int]] | None = None
    error: str | None = None
    names: frozenset[str] = frozenset()

    def merged(self, new: Baseline) -> Baseline:
        """This pending baseline with a later one taken for newly listed models (self-review
        F2): an error in either stays; per device the higher free-memory target stands."""
        names = self.names | new.names
        if self.error is not None or new.error is not None:
            return Baseline(error=self.error or new.error, names=names)
        if self.devices is None or new.devices is None:
            return Baseline(self.devices or new.devices, names=names)
        devices = dict(self.devices)
        for uuid, dev in new.devices.items():
            old = devices.get(uuid)
            if old is None or _target(dev) > _target(old):
                devices[uuid] = dev
        return Baseline(devices, names=names)


def _target(dev: tuple[int, int, int]) -> int:
    """A device's free-memory target: its baseline free plus 80% of Ollama's share then."""
    _, free, used = dev
    num, den = RECOVERED_SHARE
    return free + -(-used * num // den)


def gpu_baseline(doc: dict[str, object], names: frozenset[str] = frozenset()) -> Baseline:
    if doc.get("source") in ("apple-metal", "none"):
        return Baseline(names=names)
    if (problem := _nvidia_problem(doc)) is not None:
        return Baseline(error=problem, names=names)
    devices: dict[str, tuple[int, int, int]] = {}
    for d in _devices(doc):
        index, uuid, free, used = (
            d.get(k) for k in ("index", "uuid", "free_bytes", "ollama_used_bytes")
        )
        if d.get("basis") != "free_plus_ollama" or not isinstance(used, int):
            why = f"Ollama's share of device {index} unknown"
        elif not isinstance(free, int) or not isinstance(uuid, str) or not isinstance(index, int):
            why = f"device {index} has no free_bytes, uuid or index"
        else:
            devices[uuid] = (index, free, used)
            continue
        return Baseline(error=f"{GPU_NOT_CONFIRMED}: {why}", names=names)
    return Baseline(devices, names=names)


def gpu_recovered(base: Baseline, doc: dict[str, object]) -> str | None:
    """Why a reading taken after the empty list does not show the memory back, or None when
    it does: each device's free memory has risen from the baseline by 80% of Ollama's share
    then. Ollama's share after the list empties is no evidence: its runner has exited, so
    the share reads 0 while the driver is still freeing the memory (self-review R1)."""
    if base.error is not None:
        return base.error
    if base.devices is None:
        return None
    if (problem := _nvidia_problem(doc)) is not None:
        return problem
    now = {d.get("uuid"): d.get("free_bytes") for d in _devices(doc)}
    for uuid, dev in base.devices.items():
        index = dev[0]
        got = now.get(uuid)
        if not isinstance(got, int):
            return f"{GPU_NOT_CONFIRMED}: device {index} not measured"
        need = _target(dev)
        if got < need:
            return (
                f"{GPU_NOT_CONFIRMED}: {-(-(need - got) // MIB)} MiB of Ollama's memory "
                f"not yet back on device {index}"
            )
    return None


class UnloadError(Exception):
    """An unload or a `/api/ps` read failed, or a model stayed listed past
    `UNLOAD_CONFIRM_S` (TD-slice-4c §2.3). Its text is the light's `unload failed: <error>`."""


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
        self.recheck_s = recheck_s
        self._clock = clock
        self._sleep = sleep
        self._period = 0
        self._unload: _Unload | None = None
        self._wake = anyio.Event()
        self._pass: anyio.CancelScope | None = None
        self._logged_error: str | None = None
        self._confirm_by: float | None = None  # the confirmation window's end, while open
        # The release still to prove (#306 F13): the GPU reading taken when a read first listed
        # a model, kept across retries and offline periods until a reading proves it, since a
        # later first read lists nothing once the models are gone (self-review F1).
        self._pending: Baseline | None = None
        self._pending_period = 0  # the period that last measured it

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

    def light(self) -> Light:
        """Green online; red once offline, every slot free, a `/api/ps` read of this period
        listed nothing after its unloads and a GPU reading after it showed the memory free
        (#306 F13); yellow otherwise, with its reason."""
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
                if listed:
                    if period == self._period:
                        self._unload = None  # yellow, unloading models
                    # Measured here, though the model may leave before the next read (F2).
                    await self._note_listed(listed)
                    break

    async def _unload_all(self) -> None:
        # Every listed model is tried, so one that keeps failing never keeps another loaded;
        # the first failure is the one reported (#306 F3).
        first: UnloadError | None = None
        names = await self._ps()
        if names:
            await self._note_listed(names)
        for name in names:
            try:
                await self._unload_one(name)
            except UnloadError as e:
                first = first or e
        if first is not None:
            raise first
        # The confirmation window bounds its reads and sleeps together (#306 F5): a read still
        # out when it closes is cut off, an answer after it is not a confirmation, and the
        # light reports the failure from the deadline on, whatever is still pending.
        # An empty list is confirmed by a GPU reading taken after it (#306 F13), in the same
        # window: until one shows the memory free, the list is read again and so is the GPU.
        deadline = self._clock() + UNLOAD_CONFIRM_S
        self._confirm_by = deadline
        listed: list[str] = []
        held: str | None = None
        try:
            with anyio.move_on_after(max(deadline - self._clock(), 0.0)) as window:
                while self._clock() < deadline:
                    held = None
                    listed = await self._ps()
                    if self._clock() >= deadline:
                        break
                    if not listed:
                        held = await self._gpu_free()
                        if self._clock() >= deadline:
                            held = None  # a reading after the window confirms nothing
                            break
                        if held is None:
                            self._pending = None  # proved: nothing left to wait for
                            return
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

    async def _note_listed(self, names: list[str]) -> None:
        """A read listed models: before their unload, measure the GPU. A pending baseline from
        an earlier period whose models are all listed again is replaced, a stale or failed
        one included (second self-review 1, 2): they were loaded again since, which the
        scheduler does only once their memory is back. Otherwise a model whose unload was
        sent may still be freeing, so the reading merges in (F2)."""
        if self.capacity is None:
            return
        pending = self._pending
        period = self._period
        base = gpu_baseline(await self._fresh(), frozenset(names))
        stale = pending is not None and self._pending_period != period
        if pending is None or (stale and pending.names <= set(names)):
            self._pending = base
        else:
            self._pending = pending.merged(base)
        self._pending_period = period

    async def _gpu_free(self) -> str | None:
        """After the empty list: with a pending baseline, `gpu_recovered` against it (a failed
        one stays unproved until a restart: strict ruling A on #133); with none, nothing of
        ours is being freed, so `gpu_held`. None without a sampler."""
        if self.capacity is None:
            return None
        base = self._pending
        if base is not None and (base.error is not None or base.devices is None):
            return gpu_recovered(base, {})
        doc = await self._fresh()
        return gpu_held(doc) if base is None else gpu_recovered(base, doc)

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
            raise UnloadError(f"POST {path} for {name}: HTTP {resp.status_code}")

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
