# TD — Slice 4c: durable admin state, and handing the GPU over

**Status:** draft; Revision 4. **Date:** 2026-12-10. The design for ADR-001 §10's S4c row
(issue #39, part of #30), with the three GPU-sharing rulings that target this slice folded
in: #131 (a `control` key scope, option a), #133 (always unload on offline; the traffic
light) and #134 (report other programs' GPU memory on online, option b). #132 (offline
holds) was closed with no change.

Enforced: yes

(The `td-test-ids` check, SPEC REQ-63, reads this line. S4c's code ships as the PRs in §9.
Each PR marks the tests of the IDs its §9 row gives it with `@pytest.mark.td("<ID>")`. The
**last** one, S4c-4, set this line to `yes`, so from then on every ID of §8 must have a
passing test.)

**How to read this draft.** SPEC REQ-19a already fixes the switch, its persistence and its
tests (AS1–AS20) in detail, so this TD does not restate it: it says where each part lives,
how the parts meet the code S1–S4b built, and what the three rulings add. Every choice the
rulings and the SPEC left open is recorded as "Decided: X, because Y" in place; the
maintainer can overrule any of them by replying on the PR. §10 lists only what is a genuine
tie or a risk he must accept.

**Revision 2** applies the self-review of revision 1 (listed in PR #220's body): the PPE's
state volume moves to S4c-1, so no PR starts the PPE's node offline (§9); the sidecar never
creates the state directory in production, since its root-owned parent refuses it (§2.1, a
SPEC change); the ownership check reads modes as well as owners and skips the parents in
test mode (§2.1); a write that failed after its rename is not persisted, so a re-sent call
writes again (§2.2); a stuck slot no longer blocks the unload (§2.3); an unloaded model
still listed is waited for before it counts as a failure, and failures log on change only
(§2.3); a new offline forgets the last offline's result (§2.3); `online` takes a fresh
capacity sample (§2.5); the switch routes' body rules and log line (§2.6); and the tests
that could not fail or could not be written (AS3, AS14, AS24), with new ones for health,
redaction, logging and the settings (AS31–AS34).

**Revision 3** applies the overseer's review of revision 2: `online`'s fresh sample comes
from a new `CapacitySampler.fresh()`, since `get()` may return a cached or in-flight
measurement from before the commit. It numbers measurements rather than comparing clock
readings, joins one started after the call, and a no-op `online` reports a fresh sample
too (§1, §2.5, §9, AS29). And AS32 no longer gives an
`infer` key the switch's 200, which AS20 refuses with 403.

**Revision 4** applies the overseer's F3 on revision 3: it limits sharing a new probe to `online` calls that read the same measurement number; a call
made after another's new probe started waits for it and then gets its own (§2.5, AS29).

## 0. Scope

**In S4c** (ADR-001 §10's row, then the rulings):

1. **The switch** (REQ-19a): `POST /seriatim/admin/offline` and `/online`, the reason rule,
   idempotence, the one commit point (persist in a worker thread under an admin lock of its
   own, publish on the event loop, shielded from cancellation), epoch and revision.
2. **Durable state** (REQ-19a): `node-state.json` in the persistent state directory per
   OS, atomic and durable writes (POSIX and Windows), fail-closed start on a missing or
   unreadable file or directory, recovery by an explicit call, `seriatim-node init-state`.
3. **Refusals** (REQ-19a, REQ-37): `NODE_OFFLINE` for new gated work, first in the
   precedence (`NODE_OFFLINE`, exposure, `NODE_STARTING`, busy), answered before the body,
   with `X-Seriatim-Gate: refused`.
4. **Visible** (REQ-17, REQ-18): `/seriatim/status` reports the real `admin_state` in place
   of S4a's staged one; health reports `offline`.
5. **#131, the `control` scope:** a third key scope that allows only the switch, plus the
   read-only `/seriatim/status` and `/seriatim/health`. No Ollama route.
6. **#133, handing the GPU over:** going offline always unloads Ollama's models once
   admitted work has finished, and the state shows a traffic light: green (online), yellow
   (offline, but jobs still finishing or models still unloading, or an unload failed, with
   its reason) and red (offline, no jobs left, models unloaded, the GPU confirmed free by
   §2.3's rule).
7. **#134, handing it back:** the `online` response and status report, per device, the GPU
   memory held by processes outside Ollama's tree (S4b's measurement); `online` logs a
   `WARNING` when that is above a configured share. No release hook: the sidecar never
   calls another program.

**Not in S4c:** the gateway's side of the switch and its ordering of observations
(REQ-42a, S8, #44), including the gateway's per-node switch under the `control` scope; node
metrics (S4d, #40); the install scripts' `init-state` step beyond what the PPE needs (S5,
S6); a `?wait_s=` long-poll (Decided: not built, because a caller polling status every few
seconds is enough for a hand-over script and a long-poll adds a held connection per waiter;
reply to overrule).

## 1. Files

| # | file | what |
|---|---|---|
| 1 | `node/seriatim_node/state.py` (new) | `AdminState`, the file format, `load`, `write_atomic` (POSIX and Windows), `init_state`, the state directory per OS |
| 2 | `node/seriatim_node/admin.py` (new) | `AdminSwitch`: the admin lock, the commit point, the routes' handlers, the traffic light, the unload worker |
| 3 | `node/seriatim_node/auth.py` | `Scope.CONTROL` and the internal `Scope.ANY_KEY`; `allows` gains their rules (§2.4); `Keyring.__init__`'s scope check and `SCOPES` accept `control` |
| 4 | `node/seriatim_node/gate.py` | the two switch routes in the `control` scope; `/seriatim/status` needs `ANY_KEY` (§2.4); `Gate.quiet()` (§2.3) |
| 5 | `node/seriatim_node/proxy.py` | the admin check first in the synchronous refusal step (§3) |
| 6 | `node/seriatim_node/status.py` | `admin_state` from `AdminSwitch`, redacted for `infer` and `control` keys; `STAGED_ADMIN_STATE` removed |
| 7 | `node/seriatim_node/app.py` | health's `offline` (`NODE_OFFLINE` and its `refused` gate value exist since S1); the switch's startup read before admission; the switch routes (§2.6), `online`'s `gpu` and its warning (`_online_gpu`, §2.5); `init-state` and `keygen --scope control` in the CLI; the unload worker in the app's task group, with the switch's `recheck_s` set from `SERIATIM_NODE_UNLOAD_RECHECK_S` (S4c-3d) |
| 8 | `node/seriatim_node/config.py` | `SERIATIM_NODE_STATE_DIR` (test mode only), `SERIATIM_NODE_UNLOAD_RECHECK_S`, `SERIATIM_NODE_OTHER_USE_WARN_SHARE`; `KeyConfig`'s scope accepts `control` |
| 9 | `contract/openapi.yaml` | `AdminState` (`light`, `light_reason`, `cleared_at`), the `control` scope and `x-seriatim-scope` on status and the switch routes, `OnlineResult`, `other_used_bytes` |
| 10 | `ppe/`, `tools/ppe_guard.py` | a state volume per node, and `ppe up` runs `init-state` when it creates one, or finishes one an interrupted or failed `up` left (S4c-1; #250), in the one-off first-init container (`seriatim-ppe-first-init`), after `up` creates the node containers and before it starts any of them, so no admin write can race the initialisation (SPEC §8.3; #284); P13 (S4c-4) |
| 11 | `node/seriatim_node/capacity.py` | `Device.other_used_bytes`, in the report per device (§2.5); `CapacitySampler.fresh()`: a sample whose measurement started after the call (§2.5); measurements numbered, `_Run` and the cache carry the number, and `_Run` its own document; `get()` unchanged; `gpu_view` and `over_share` (S4c-3b), `online`'s `gpu` from a report and the devices above the share |
| 12 | tests (§8) | `tests/node/test_state.py` and `tests/node/test_admin.py` (new), additions to `test_http_auth.py`, `test_http_status.py`, `test_capacity.py` (AS29's sampler half, AS30), `harness.py` (`other_used`, `drop_other_used`, `kcap1`'s rule, the `OnlineResult` validator), `test_http_online_gpu.py` (new: AS29 and the `online` half of AS33 through the route), `test_http_admin.py` (AS33: a line that fails to write while an answer is cancelled; AS23 through the running app; AS34's re-check through the running app, S4c-3d) and the config tests (AS34's share; its re-check part in S4c-3d); `tests/node/test_admin_unload.py` (new, S4c-3c: AS23–AS28 on a fake Ollama and a virtual clock), `test_gate.py` (`Gate.quiet()`); `tests/behaviour/test_ppe_unload.py` (new, S4c-3c: the unload form on the PPE's Ollama, §2.3) |

## 2. Modules and functions

### 2.1 `state.py`: the file and its writes (REQ-19a, "It survives a restart")

```python
@dataclass(frozen=True)
class AdminState:
    offline: bool
    reason: str | None
    since: str | None        # RFC 3339 UTC
    changed_by: str | None   # the key id; None in test mode and after init-state
    epoch: str               # 32 lowercase hex characters
    revision: int            # >= 0

def state_dir(platform: str, env: Mapping[str, str], test_mode: bool) -> Path
def load(directory: Path) -> AdminState | Lost      # Lost(reason="state file missing" | "state file unreadable")
def write_atomic(directory: Path, state: AdminState) -> Written | FailedBefore | FailedAfter
def init_state(directory: Path) -> InitResult       # created | already | unreadable
def new_epoch() -> str                              # secrets.token_hex(16), never the zero epoch
```

- **The file** is one JSON object with exactly the six fields and a `format: 1` key.
  Anything else (a missing or extra key, a wrong type, an epoch that is not 32 lowercase hex
  characters or is the zero epoch, a negative revision, an `offline: false` with a reason,
  a reason the switch's route would refuse, a `since` that is not RFC 3339 in UTC naming a
  real instant (`2026-12-11T06:45:00Z`, a fraction allowed: the subset of the contract's
  `date-time` the switch writes, so uppercase `T` and `Z`, at most 9 fraction digits and
  no leap second, #237 F3), or a string field holding a lone
  surrogate, which status's UTF-8 answer could not encode, #209)
  is unreadable. Decided: strict, because a half-valid file is the case fail-closed exists
  for; reply to overrule.
- **`write_atomic`** is REQ-19a's sequence, with one change (the next point): a temporary file `node-state.json.<pid>.<8 hex>.tmp`, opened
  `O_CREAT | O_EXCL`, mode 0600, written and fsynced; then `os.replace` and an fsync of the
  directory (POSIX; on macOS each fsync is `fcntl(F_FULLFSYNC)`, since macOS's `fsync`
  does not flush the drive's cache; a file system that refuses it with `ENOTSUP` or
  `EINVAL` gets a plain `fsync`, which survives a crash of the OS but may not a power
  loss. Decided: fall back rather than fail, because the state directory's default is on
  the boot volume (APFS, which supports it) and a failing write would keep a node on an
  odd volume offline for good; reply to overrule), or a close, then `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING |
  MOVEFILE_WRITE_THROUGH)` through `ctypes`, retried up to 5 times 100 ms apart on
  `ERROR_SHARING_VIOLATION` or `ERROR_ACCESS_DENIED` (Windows). Its three results map to
  REQ-19a's outcomes: `Written`; `FailedBefore` (the temporary file is removed, nothing
  changes); `FailedAfter` (the directory fsync failed, or on Windows the move failed and
  the temporary file is gone, so the rename happened).
- **A missing directory is not recreated in production.** REQ-19a says every write
  recreates it, but it also says every parent is owned by an administrator, so the
  service account cannot create it there (`/var/lib` is root's, and so are its macOS and
  Windows counterparts; a directory Windows let it create would inherit its parent's ACL,
  not REQ-57's). Decided: in production a write to a missing directory is `FailedBefore`
  (500 `INTERNAL`, "state directory missing: re-run the install step"), and the live state
  stays as it was: a node that started offline stays offline, and an online node whose
  directory was removed stays online after that `offline` (#243 F16); a start with the
  directory still missing fails closed. The install scripts' step (create the directory as an
  administrator, then `init-state` as the service account, REQ-57, REQ-58) is the
  recovery. In test mode (`SERIATIM_NODE_STATE_DIR` under a temporary directory) the write
  recreates it with mode 0700, so AS16 tests REQ-19a's recovery there. The SPEC's sentence
  changes with S4c-1 (§7). Reply to overrule.
- **`init-state` refuses a path that is a symlink or not a directory** (POSIX), before it
  changes a mode or writes, and leaves it untouched. On Windows it does not check this,
  as Windows has no ownership check here (the installer's ACL is REQ-57's); a junction
  there is the installer's to prevent.
- **`init-state` checks what it cannot repair before it creates anything** (POSIX: an existing directory owned by another account, and in production mode the parent chain, the
  same rule as the startup check: root-owned, not group or other writable unless sticky),
  so a refusal by these pre-write checks creates no new state file for a rerun to inherit
  (#260 F12-B); a file already present is left as it was.
  The directory's own mode is still checked after, since `init-state` may set it first; a
  refusal there can leave the newly written file in place. The invalid-`since` case (F12-A) was already refused by
  `decode`; the `since-words` case of the unreadable-file test pins it.
- **Stale temporary files** (`node-state.json.*.tmp`, left by a kill mid-write) are
  removed at startup, after the file is read, and only when it was read: a directory that
  failed the ownership check is not the sidecar's to change, and a lost state's directory
  is left for the operator to inspect. Decided (S4c-2b); reply to overrule.
- **The OS seam.** `write_atomic` takes an `Fs` protocol (open, write, fsync, replace,
  fsync_dir, move_file_ex, exists, remove) whose real implementation is the default. Tests
  inject failures at each step through a fake `Fs`, so AS7 and AS8 need no real disk fault.
- **Ownership** on POSIX is checked at startup, not set, and again before every write the
  switch makes, and a directory the check refuses before the write is never written
  (#237 F1); one refused only by the check after the write (below) may already hold the
  new file (#243 F11). For
  `online` it is `FailedBefore` (500 `INTERNAL`, the node stays as it is), so the switch
  never reports a recovery the next start would undo. For `offline` it is
  `FailedAfter(written=False)` (500 `INTERNAL`, memory takes the new state, not
  `persisted`, and the `ERROR` says "in memory only, not persisted" rather than the power
  loss line), so an emergency `offline` takes effect. Held in memory only, it takes a new
  epoch at revision 0, as a fail-closed start does (#243 F9): in the file's epoch, an
  ordinary restart after the directory is put right would read a lower revision of that
  epoch, which REQ-42a's gateway ignores, keeping the stale offline; a different epoch is
  reconciled instead. Each such call, re-sent while the directory stays refused, takes another new epoch. Decided (#243 F9); reply to overrule. A start while the directory stays
  refused reads it as unreadable and starts offline; once it is put right, whatever file
  is there is read, which may be the old one, so the 500's error says to re-send
  `offline` before any restart.
  Decided (#237); reply to overrule. The check runs again once `write_atomic` has put the
  file in place (#243 F1), so an owner or mode change during the write is caught as well:
  `online` then answers `FailedBefore(disk_changed=True)` (memory unchanged, `persisted`
  cleared, since the file may now say online) and `offline` `FailedAfter(written=False)`
  (the file may hold the offline, but a refused directory is no record to rely on, so it
  counts as in memory only and the next call writes again).
  On POSIX the second check is `landed_problem`: it opens the directory once (no symlink
  followed), checks its owner and mode by `fstat`, reads the state file relative to it,
  which must hold exactly the bytes written (read on to EOF or one byte past them, since
  one `read` may return less, #243 F5), and then confirms the path still names that
  directory and runs the ownership check again on what the path names now, so an owner or
  mode changed while the file was read back is refused too (#243 F1, round 4). Last, the
  state file's name, looked up through the held directory, must still be the file read
  (device, inode, size, modification and change times), so a file restored, removed, or
  rewritten in a way that changes its size or timestamps during the read-back is refused
  too (#243 F10); a same-size rewrite within one timestamp tick can escape that comparison
  (REQ-19a, #243 F18). A late refusal keeps a failed
  directory fsync's own error in its message (#243 F12). A path
  check alone would pass a valid directory swapped in during the write (#243 F1, round
  3), though the write went elsewhere.
  A write that fails before the rename is checked against the directory again (#243 F4):
  if the directory is refused by then, the result is the refusal (`offline` in memory
  only, `online` refused), not the I/O error. A directory that still passes
  keeps the write's own `FailedBefore`, and a missing one answers `NO_DIRECTORY`
  with that error kept (#243 F17); both leave the live state as it was
  (online stays online, #243 F16).
  A change after that second check is one the next start meets, as any later change is.
  A missing directory is looked up once: production answers `NO_DIRECTORY` from that
  lookup, and test mode's `write_atomic` creates it, which the second check covers. A
  directory found and then gone before the rename (at the pre-write check, or at the
  check after a failed write) is absence too, in either mode: `NO_DIRECTORY`, and the live
  state stays as it was, as at the first lookup, never the refusal's memory-only `offline`
  (#243 F17). That holds at each lookup of the check, the ownership lookup included:
  `directory_problem` answers `GONE` for a directory (or parent) not found, never a
  problem string, and `load` takes `GONE` for a missing directory too (#243 F17, round 10). A
  lookup that fails for any reason but absence (a parent denying traversal) is a refusal,
  never a missing directory, both here and in `load` (#243 F2). The directory is owned by the
  process's effective uid with no group or other permission bits. Every parent up to `/`
  is owned by uid 0 and has no group or other write bit, unless it has the sticky bit. The
  group is not checked: macOS's parents are `root:admin` as often as `root:wheel`, and the
  write bits are what decide whether another account can rename or replace the directory.
  A failed check is logged at `ERROR` naming the path and the bit, and the state is
  treated as unreadable, so the node starts offline. **In test mode** only the directory
  itself is checked, since CI's temporary directories sit under parents that are not
  root's. Decided: check and fail closed, because a directory another account can replace
  defeats the durable state; the install scripts (S5, S6) set the ownership.
  Windows' ACL is set by the installer (REQ-57) and not checked by the sidecar in S4c.
  Decided, because reading and judging a DACL is a slice of its own; reply to overrule.

### 2.2 `admin.py`: the switch and its commit point (REQ-19a, "One commit point")

```python
class AdminSwitch:
    def __init__(self, directory: Path, gate: Gate, ollama: httpx.AsyncClient,
                 capacity: CapacitySampler | None, settings: AdminSettings,
                 fs: Fs = REAL_FS, clock=time.monotonic, wall=time.time) -> None
    def start(self) -> None                      # reads the file; before the first admission
    @property
    def started(self) -> bool                    # start() has run (the lifespan's check)
    @property
    def offline(self) -> bool                    # read by the proxy's synchronous step
    def view(self) -> dict[str, object]          # contract AdminState, with the light
    async def set_offline(self, reason: str | None, key_id: str | None) -> Result
    async def set_online(self, key_id: str | None) -> Result
    async def run_unloader(self) -> None         # in the app's task group (§2.3)
```

S4c-2b builds the switch with only what it uses so far: the directory, test mode, the
`Fs`, the platform, a wall clock and the loader. Its calls return a `Result` (the state,
whether it changed, and the write's error for a 500), and `persisted` says whether the
published state is known to be on disk. The gate, the Ollama client, the sampler and the
settings join in S4c-2c and S4c-3. `set_offline` refuses a reason that fails REQ-19a's
rule with `ValueError`, so a state it writes is always one the next start can read.

- **The admin lock** is an `anyio.Lock` owned by the switch, never the gate's lock.
- **A change** is: take the admin lock; compute the new state (or return the no-op);
  inside `anyio.CancelScope(shield=True)`, and in a task of its own awaited through
  `asyncio.shield` (as TD-slice-1's S12 does for the proxy's `finally`), run `write_atomic`
  with `anyio.to_thread.run_sync`, then publish (assign `self._state`) in one synchronous
  step on the event loop; release.
  Admission (§3) reads `self._state.offline` synchronously, so publish and admission never
  interleave.
- **The no-op rule**, as REQ-19a words it: `online` on an online node is a no-op whatever
  the key (so the first `online` after `init-state` writes nothing either); `offline` on
  an offline node is a no-op only when its reason and key match the published ones, and
  otherwise replaces `reason` and `changed_by`, keeps `since` and increments `revision`.
  The rule applies only while the published state is `persisted`. A fail-closed start's
  in-memory state, a state published after `FailedAfter`, and a state kept after
  `FailedBefore(disk_changed=True)` (an `online` refused after the write, when the file
  may say online) are `persisted: False`, so the next call writes: an otherwise identical
  `offline` must write over a file that may say online. That is what makes REQ-19a's "re-sending the same call is safe"
  true after a failed directory fsync: the re-send fsyncs again, rather than answering 200
  from memory.
- **Cancellation.** Starlette does not cancel a handler when its client disconnects, so the
  shield matters for the cancellations that do happen (shutdown, the server's own
  timeouts). anyio's shield holds off a cancel scope's cancellation only; a server shutting
  down cancels the request's task with asyncio's `Task.cancel()`, possibly more than once.
  Each such cancellation lands on `asyncio.shield`: the write and the publish go on, the
  admin lock stays held, and the cancellation is raised once the write and any publish are
  done. AS14 covers both: a cancel scope, and repeated `Task.cancel()` on a real asyncio
  task.
- **Logging:** each committed change at `WARNING` with the key id, the reason and the
  previous state; a fail-closed start at `ERROR`; `FailedAfter` at `ERROR` saying the change
  may not survive a power loss, or for `FailedAfter(written=False)` (a refused directory)
  that it is in memory only, not persisted; `FailedBefore` at `ERROR` saying the state was
  not changed.

### 2.3 The traffic light and the unload (#133)

**The light** is derived, never stored in the file:

| light | when | `light_reason` |
|---|---|---|
| `green` | `offline` is false | null |
| `yellow` | `offline` is true, and a slot is held, draining or stuck, or the models are not yet confirmed unloaded, or the list is empty but the GPU's release is not yet confirmed (the red row's rule) | `jobs finishing` (a slot held or draining), `slot stuck` (a stuck slot), `unloading models`, or `unload failed: <error>`. An unconfirmed release is `unloading models` while the offline period's first confirmation pass is still open (or `slot stuck` while a slot is stuck, since stuck slots count as quiet and the unload runs), unless an earlier pass of the period already failed (an unload's 404, say): a recorded failure stands until the next pass records its own result, so it shows instead (#317 F1), except at the deadline: once the pass's 15 s window has closed while the pass is still in it (a read still out, or the pass sleeping between reads: `_confirm_by` stays set until `_unload_all` leaves the window), the light reads `unload failed: not confirmed within 15 s` at once, over any earlier failure, before the pass records a result (the deadline paragraph below, #318). That deadline reason comes from the open window, not from a recorded result: it lasts only until the pass leaves the window and records its own result, which then shows in its place (and may be the same text). The result a pass records on an unconfirmed release is `unload failed: GPU memory not confirmed free: <why>` at once for a reading that can't prove a release (`none` or another source, an NVIDIA device whose Ollama share is unknown, or a failed baseline, #310) returned before the deadline; one returned at or after it is discarded, whatever its source. A `/api/ps` confirmation read that fails with no cut also records its own failure at once, whenever it fails, before the close, at it, or after it before the cut takes effect (`GET /api/ps: HTTP 500`, say, #331): the pass ends there and does not wait for the deadline. Otherwise, when the pass reaches the deadline, the window's close decides it, by whether the close cut the pass off (the deadline paragraph below): an `unavailable` reading, read again each `QUIET_POLL_S`, records its reason only if the close came in the sleep just after it; any other cut, during a `/api/ps` or GPU read or in the sleep after a nonempty list, records `not confirmed within 15 s`; and `still loaded after 15 s: <models>` is recorded only when the last list named a model and no cut came (that read answered after the close, or the sleep after it ended at the close); with no cut otherwise, a GPU reading returned at or after the close included (discarded, whatever its source), it records the `unavailable` reason if the pass ended in the sleep after one, else `not confirmed within 15 s`, a window that closed before the first confirmation read included. A recorded failure then stays through the retries until a later pass records its own result or confirms |
| `red` | `offline` is true, every slot is free, a `/api/ps` read made during this offline period, after its unloads, listed nothing, and the GPU was then confirmed free (below): on macOS (`darwin`, any Mac, whatever the probe setting: Apple Silicon's unified memory is the supported hand-off; an Intel Mac, outside it, takes the same shortcut, so its red is no proof of a discrete GPU's release, #319) or with `SERIATIM_NODE_CAPACITY_PROBE=cpu-only` the empty list suffices, with no reading taken; otherwise a GPU reading after it must show the memory free: `apple-metal`, or on NVIDIA the proof of release (below, #310); until one does (`auto` finding no probe, a pinned `none`, an NVIDIA reading short of the proof) the light stays yellow | null |

`cleared_at` is the RFC 3339 time the light last turned red, and null otherwise.

- **A stuck slot keeps the light yellow** with `slot stuck`, though the models are still
  unloaded (it does not block the unload). Decided, because a stuck slot means closing
  upstream was not proven (S1), so the GPU may still be in use, and red is a promise that
  it is free; a restart clears a stuck slot (REQ-12a). Reply to overrule.
- **Each offline period starts afresh.** `set_offline`, on a change from online, bumps a
  period counter and clears the unloader's last result, so a red from an earlier period
  is never shown; the unloader drops a result whose period is not the current one.
- **The startup quarantine** counts as draining, so a node that starts offline is yellow
  (`jobs finishing`) until its quarantine ends, then unloads, then turns red once the
  list is empty and the GPU confirmed free (below), as in any offline period; where the
  rule needs a reading that can't prove a release (`auto` finding no probe, NVIDIA) it
  stays yellow with `unload failed: <error>`. It never reports red before `/api/ps` has
  been read.
- **Health** does not change with the light: `offline` is health's one reason for an
  offline node (REQ-18), whatever its colour. Decided: a failed unload is not a health
  reason, because the node is already out of routing as offline and a second reason
  would add nothing for the gateway; the light and its reason carry the failure. Reply to
  overrule.

**The unload worker** (`run_unloader`) runs for the process's life:

1. While online, it waits on an `anyio.Event` that `set_offline` sets.
2. While offline and not red: every `QUIET_POLL_S` (1 s) it asks `Gate.quiet()` (no slot
   held or draining, so a stuck slot does not block it; a new read-only method that
   expires drains as `slots()` does). Once quiet, it reads `/api/ps` and sends one unload
   for each listed model, then reads `/api/ps` once a second. Before the unloads, when
   the read listed a model, it measures the GPU for the release they will start (the
   baseline, below, #310), as the red re-check does when its read lists one. Ollama expires a runner
   after the unload answers, so a model still listed is `unloading models` for up to
   `UNLOAD_CONFIRM_S` (15 s); empty within it,
   with the GPU then confirmed free (below): red. A model still listed after it, or any
   call failing, is yellow with `unload failed: <error>`, retried every `QUIET_POLL_S`
   with the delay doubling to at most `SERIATIM_NODE_UNLOAD_RECHECK_S`. The `WARNING` is logged when the
   error first appears or changes, and an `INFO` when it clears, never once per retry.
3. While red: every `SERIATIM_NODE_UNLOAD_RECHECK_S` (30 s by default) it reads `/api/ps`; anything loaded since (a
   local client on Ollama's loopback port) turns the light yellow (`unloading models`) and
   it unloads again. Before that re-check, status, which reads `/api/ps` itself, may list
   a model first. Status takes the unloader's red (`red_mark()`) as its `/api/ps` read
   begins, in that read's own task, after any scheduling delay (#316 F1). If that red
   stands and the read lists a model, `saw_models(mark)` drops it (#314): the light is
   yellow (`unloading models`) beside the list, and stays so though the model goes. The
   re-check then sends an unload for each model its own read lists (none if the model has
   gone) and confirms again as in step 2: an empty read and the GPU confirmed free by
   §2.3's rule (on macOS, or with `cpu-only`, the empty read suffices and no reading is
   taken), then a new red with its own `cleared_at`.
   A red reached while the read was out (another mark) stands, since the list may predate
   it, but that response is still yellow: red never stands beside a nonempty
   `loaded_models`, and the next status read listing nothing shows that red with its
   original `cleared_at`. An empty or failed status read changes nothing. Decided:
   status doesn't wake the unloader early, so a status poll never drives unload traffic;
   the re-check does it within the re-check interval. The switch's 200 reports the same light once status
   has dropped the red.
4. `set_online` cancels the pass in progress (its cancel scope). An unload request already
   sent may still complete, and can evict a model that a request admitted just after
   `online` has loaded; that request then waits for a reload, and its answer is unchanged.

**The unload request** is the sidecar's own call to Ollama on the proxy's upstream client:
`POST /api/generate` with `{"model": <name>, "keep_alive": 0}` and no prompt, 10 s timeout.
It is the one form, for an embedding model too: the pinned build's generate handler
answers an empty-prompt `keep_alive: 0` request by unloading, before its completion
capability check, so an embedding model is not refused. There is no `/api/embed` form: its
handler schedules a runner before its empty-input return, so it could load a model that has
already gone just to unload it (#306 F2). It is not a client request: it never passes the
gate, never takes a slot and is not logged as an access line (each request is logged at
`INFO` as `unload model=<name> path=<route> result=<…>`). Every listed model is sent its
request even when an earlier one fails; the first failure is the light's. A `/api/ps` read
counts only as a list of entries each naming a model, parsed by status's own parser
(status's `_json`: UTF-8 only, no BOM, nothing the outgoing JSON could not encode, #306
F10); any other body is `unload failed: GET /api/ps: unreadable body`, never red. Every one of the sidecar's calls asks for
`Accept-Encoding: identity` and refuses any other encoding unread, as status's read does
(`unload failed: <method> <path>: refused Content-Encoding`). The 15 s confirmation window
bounds its reads and sleeps together: its close cancels a read or a sleep still in
progress, and the pass counts as cut off only when its cancel scope catches that
cancellation (a read whose answer is delivered before the cancellation reaches the task
completes uncut). From the close until the pass has left the window the light reads `unload
failed: not confirmed within 15 s` (`_confirm_by` stays set until `_unload_all` leaves
it). The pass then records its own result, decided by whether the close cut it off (#318).
Cut off, it records `GPU memory not confirmed free: <why>` if the cut came in the sleep
just after a GPU reading that is read again (`unavailable`, or a retryable NVIDIA
reason: §2.3's proof; `held` is reset before each read), and `not
confirmed within 15 s` for any other cut, even when the last list named a model, since a
cut-off pass no longer knows that list holds. Not cut off (a read whose answer came at
or after the close, before the cut took effect, or a sleep that ended at it), it records `still loaded after 15 s: <models>` if
the last list named a model, the reading's reason if it ended in the sleep after a GPU
reading that is read again, and `not confirmed within 15 s` otherwise: an empty answer, or
a GPU reading, that came after the close confirms nothing, and a window that closed
before its first read confirms nothing either. The one exception is a `/api/ps` read that
fails uncut: whenever its failure is delivered before the cancellation reaches the task,
before the close, at it or after it (an `HTTP 500` at 15 s or 15.1 s, say), it ends the
pass at once with the call's own failure (`unload failed: GET /api/ps: HTTP 500`, say), as
the first list's failure ends it before the window opens (#331). An unload's failure
doesn't end the pass at once: every listed model is still tried, and the
first failure is recorded only after the last unload (AS25, #306 F3). After any failed call, a red re-check's
included, the next waits the backoff's delay. The form is checked against the PPE's pinned Ollama for a generation model and an
embedding model by `tests/behaviour/test_ppe_unload.py`, in the `ppe` job, from S4c-3c
(#306 F2); a model type it does not unload is a finding for this TD, not a silent gap.

**The GPU confirmed free** (#306 F13; ruling A on #133: red needs proof). On a discrete
GPU the pinned scheduler removes a runner from its loaded map, which `/api/ps` reads,
before the driver has given its memory back, and by then the runner has exited, so
Ollama's share already reads 0. An empty list, and the share after it, prove nothing. So
after an empty read, `_gpu_free` takes a capacity measurement through the sampler's
`fresh()` (TD-slice-4b §2.5; started after the read, never a cached one), and
`gpu_held(doc)` judges it: `apple-metal` (unified memory) has nothing to wait for. On
macOS no reading is taken (`unified_memory`), so an Apple budget read that fails can't
hold the light (#306 F21), and none is taken when the operator set
`SERIATIM_NODE_CAPACITY_PROBE=cpu-only` (`no_gpu`, set by the lifespan), their word that the
node has no GPU (#313). A `none` reading proves nothing. With no warning it is `auto`
finding no probe, which a discrete GPU whose tool is missing (not on the sidecar's PATH,
or not NVIDIA) reads the same, or a pinned `none`, which REQ-16 defines as reporting
without a probe and which a node with a GPU may already use to turn reporting off (#317
F2): `GPU memory not confirmed free: no proof of release from 'none': no GPU probe ran;
on a node with no GPU set SERIATIM_NODE_CAPACITY_PROBE=cpu-only`.
With warnings it is a probe that ran and says why it saw no GPU: NVIDIA, pinned or chosen
by `auto`, with `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` empty or `-1` (TD-slice-4b M8), whose
reason gives the warnings instead, `… no proof of release from 'none': CUDA_VISIBLE_DEVICES
hides every GPU` (#317 F1), since the tool was found and `cpu-only` is not the fix. Decided: a new
value, `cpu-only`, not `auto`'s `none` or a pinned `none`, is the evidence of a node
without a GPU, because ruling A keeps the light yellow wherever the evidence is
inconclusive, a pinned `none` already meant only "don't probe" (#317 F2), and one setting
can't contradict itself as a separate no-GPU flag beside a pinned probe could; the reason
tells a CPU-only node's operator the one setting to change; reply to overrule. The macOS
shortcut is for Apple Silicon's unified memory, the only Mac SPEC §7.4 deploys. An Intel
Mac, whose Apple probe reports `none` (TD-slice-4b M10), is outside the supported hand-off:
as `darwin` it takes no reading, so it turns red on the empty list with no proof for a
discrete GPU. That behaviour predates #313 and is left as it was, since there is no probe
here to prove a release with on such a Mac (#317 F2). Any other source (`none`, or one this
TD doesn't know) can't prove a release: returned before the deadline it fails the pass at
once, so the GPU isn't probed every second through the window, while an `unavailable` one
is read again.

**The proof of release on NVIDIA** (#310; #306 F13, F18, F19). The pinned scheduler waits
for a GPU's free memory to grow by more than 75% of the unloaded runner's estimated VRAM
(`waitForVRAMRecovery`), and after its 5 s timeout loads anyway. The sidecar's rule is its
own and stricter: free memory back by at least 80% of what Ollama held, per device and in
total, with Ollama's measured share at 0, and no timeout that turns red.

- **The baseline.** `_note_listed` takes a fresh reading before any unload whenever a
  `/api/ps` read lists a model: the pass's first read, the red re-check's, or a
  confirmation read with an entry (name and `size_vram`) the last measured listing lacked,
  or any model after an empty read in the window. Each listing, a shrunken one too, is the
  next one's reference, so a model back after leaving it is measured again; a same-size
  reload with no empty read between is not told apart. On each device (by `uuid`) where
  Ollama holds memory the target is free memory plus 80% of Ollama's share
  (`free_plus_ollama`, or the `free_plus_ps` estimate, which may set a target but never
  proves a release); a device where it holds nothing has no target, so another program's
  allocation there holds nothing. The rest of the summed `size_vram`, capped at the memory
  in use outside Ollama's processes, is memory no reading can place: a runner that expired
  after the list was read still holds driver memory with a share of 0. With one model
  holding VRAM it is the part credited to no Ollama process; with two or more it is all of
  it, since the reading sums Ollama's memory per device, not per runner. On one device it
  adds 80% of itself to that device's target; on two or more no reading can name its
  device, so the baseline fails (`<n> MiB listed with no process holding it, on no device
  the reading can name`). A reading that can't be judged (`unavailable`, a transition, a
  device missing its index, `uuid`, free or total memory, or Ollama's share, or one over its total, whatever
  the device count, #342 F26, #364) is taken again
  `QUIET_POLL_S` apart, up to `BASELINE_TRIES` (3) in all; one still failing, or a
  `size_vram` that isn't a count, is a failed baseline.
- **When a baseline is kept.** The pass's own good baseline always is, since a refused
  model may still expire. Its failed one is kept once an unload may have started (accepted,
  a 5xx, a timeout, a lost connection, or `online` cancelling while one is out); if Ollama
  refuses every unload with a 4xx it is dropped and the next pass measures again. One
  taken during the confirmation window or by the red re-check is kept at once, failed or
  not, since that model isn't unloaded there. Such a measurement runs to its end past the
  window's close (bounded by the probe's limits and `BASELINE_TRIES`), and a listing
  answered at the close is measured too; the pass still fails (`not confirmed within 15 s`
  or `still loaded`). Going online cancels it at once (`_period_changed`; a shutdown waits):
  the model's release then stays unproved, a failed baseline (`a listed model's release
  was not measured`) until the sidecar restarts. Going online during the measurement
  before the pass's own unloads keeps nothing, since no unload was sent.
- **One pending release,** kept across passes and offline periods until a reading proves
  it. A later baseline merges in, the higher target standing per device, unless its
  reading shows free memory alone at every pending target; only then is it replaced.
  Ollama's share doesn't count there, as another runner's memory is no sign a departed
  one's came back, and a reload alone discharges nothing (F19). Where that reading's free
  memory alone doesn't show a pending target met (Ollama's share there is no evidence,
  even when free memory plus it reaches the target, #346), the two releases can't be told
  apart, so the later one's rise (its target less the free memory read) adds to the
  pending target, up to the most free plus Ollama memory measured there (#342 F22); the
  same holds for an allocation the proof's reading shows. A listing is read again when
  every (offline period, name, `size_vram`) in it was in the previous listing the pending
  release covers, the first baseline's included: its rise isn't added again (#346, #373 F2),
  so a retry after a 404 leaves the target alone. A listing with a runner not in the
  previous one (a new name, a new size, a later offline period, or a runner that left a
  listing, with others still listed or none with VRAM, or an empty list whose GPU probe proved
  nothing, and is back: its departure was seen,
  so its return is a new allocation, #373 F1; that holds for an empty list wherever it is
  read, a pass's first read too, #374) adds its whole rise, though
  another runner's rise on the device is the same size (#373 F1); a reading with no listing,
  a share seen after the empty list, is told only by its rise, and only of an earlier reading
  with no listing that measured a share on the same device: the first one there after a listing
  (a sample that measured nothing, over its total or unattributed, doesn't count) is a runner
  loaded since that read, so it adds
  its whole rise though a listed runner's was the same size, and the same share read again after
  it adds nothing (#375). Such readings keep their own history, apart from the listed rises: a
  reading whose rise the target already covered adds nothing and leaves the run's earlier credit as it was, so a larger share after it adds its
  whole rise only when the run has added nothing yet, and otherwise its rise less the total added so far, not the difference from the covered reading (#375 F1, #380 F1). A reading that sets a device's first target counts
  its whole rise as added, so the same share growing adds only the growth (#375 F1). The credit is cumulative over the
  device's run: a larger reading adds its rise less the total already added during the run, not
  less the preceding sample's addition alone. With rises of 240, 400 and 480 MiB (samples of 300,
  500 and 600 MiB at 80%), AS23 checks additions of 240, 160 and 80 MiB; crediting only the
  preceding 160 MiB would add 320 MiB for the third (#379). Worked example with a covered reading
  between (not an AS23 case): rises of 240, 200 and 300 MiB add 240, 0 and 60 MiB, since the
  covered 200 leaves the 240 already credited and the 300 adds its rise less that 240. This
  holds when the 240 and 300 readings each leave free memory below the pending target (the 200
  reading leaves it at or above), and at each of those two readings the cap (the most free plus
  Ollama memory measured on the device) is at or above the pending target at that reading plus
  its addition, so the cap trims neither; where it isn't, that reading adds only what fits under
  the cap, and the run's credit is the amount actually added, so a later rise is measured from
  that, not from the untrimmed figure (#380 F1). A nonempty
  listing ends the run though no GPU source is measured with it (source `none`), so
  the history is reset when the listing is read, not only when a measured one is merged (#375 F1).
  A listing that is read but not measured (no GPU source, or nothing new in the window) keeps,
  as the previous one, only the runners the release already had and it still names: one it lacks
  has left, so its return adds its own rise (#375 F1), and one it newly names has had no rise
  counted, so its first measured rise adds (#377). An entry of unknown `size_vram` hides no
  other entry (#378), but keeps no runner, its own name's included: it may be a replacement, so
  the next measured rise there adds, which can only delay red. The same holds for a listing whose
  failed baseline is dropped because Ollama refused every unload (4xx). In the confirmation
  window an unmeasured listing is no reference either: the next read of those runners measures
  them. A listing with no runner on the GPU reads none again, so a share read with it adds its
  whole rise, which can only delay red.
  A reading after the
  empty list that measures no Ollama share on a device ends this deduplication on that
  device, keeping the targets: the runners read there are gone, so a later allocation, named or
  not, adds its own rise though its name and size match (#373 F1, F2). It is per device: a
  zero beside another device's share ends the zero device's only, and a device the reading
  omits (like `gpu_recovered`'s missing uuid) is unmeasured, so it keeps its own. The latest
  listing stays; a rise already ended on a device isn't subtracted again, so a name read again
  there adds its rise. An estimated zero ends it too, which can only delay red. Decided: per
  device, because a mixed sample can include a finished runner and an active one; reply to
  overrule. Whatever is
  added, the target never falls below the new reading's own (#373 F3), and the cap holds.
  Decided: names over sizes alone, because equal-sized runners are common; the cost is that
  a runner growing between listings stacks its whole rise (up to the cap), which only
  delays red; likewise a runner whose share was read before it was listed, after such an
  end, may add its rise again when it is listed, which can only delay red too (#373 self-review);
  reply to overrule.
- **The proof.** After the empty list a fresh reading must show Ollama's measured share at
  0 on every device (otherwise `Ollama holds <n> MiB on device <i>`, F18). Such a share is
  a runner loaded since the list was read, so free memory plus 80% of it joins the pending
  release on its device, with nothing pending too. Devices are read one by one: one whose
  share is unknown fails that pass at once, and only that pass (`Ollama's share of device
  <i> unknown`), and sets
  nothing, as in a transition. One reading free plus Ollama's share over its total, which
  no device can hold (#344), is different: it adds no target for that device, but the pass
  stays retryable, so a later valid sample in the same confirmation window can still prove
  the release. On any device count, one device included, the invalid confirmation sample sets no
  target there, and only a later valid reading can prove the release. A baseline reading over its
  total is read again too (#364): it fails the baseline only once all three attempts have, and a valid
  retry supplies the baseline. Decided: that device's share is dropped, not capped at
  its total, because a target no reading can reach holds the light yellow until a restart;
  reply to overrule. Decided: no failure until a restart for it, because one
  failed process query would otherwise end every later proof, which an equally blind
  transition does not; reply to overrule. An estimated share is read again (`device <i>'s
  Ollama share only estimated from /api/ps`). Every device must be at its target (`<n> MiB
  not yet back on device <i>`; `<n> MiB not shown back: Ollama listed it with no process
  holding it` for the unplaced part, which may be back and taken by another program;
  `device <i> not measured` if the reading lacks it). A proof clears the pending release
  and the period's measured release, so a later re-check needs a new one; red follows.
  Known limit (F18, option A pending the maintainer's reply on #310): a reading can't tell
  whose memory came back, so another program freeing as much on the same device during
  the driver's lag gives a red a few seconds early.
- **A release measured in this offline period** (ruling A on #133). Red on NVIDIA needs a
  good baseline with a target taken in the current offline period, since the GPU was last
  shown free. With none (an empty first list, a restart while offline, only CPU-only
  models, a release pending only from an earlier period, or nothing holding GPU memory
  measured since the last red), the pass fails at once: `GPU memory not confirmed free: no
  release measured: no model holding GPU memory was listed and measured since the node
  went offline or the GPU was last shown free`. A runner may have expired just before, and
  a driver can hold memory flat and return it in one step, so flat readings can't tell
  that from an idle GPU. A model listed later in the period is measured and proved as
  usual. The cost, accepted with the ruling: a node that goes offline with nothing loaded,
  or restarts offline, stays yellow with the reason shown. Decided: no settle timer,
  because ruling A turned one down (option B) and a longer flat run still allows a false
  red; reply to overrule.
- **A failed baseline** proves nothing: the light stays yellow with `GPU memory not
  confirmed free: no reading before the unload: <why>` until the sidecar restarts. No
  reading is taken after the empty list, and a later baseline merged with it stays failed;
  the passes still read `/api/ps`, unload and confirm the list. Decided: no recovery short
  of a restart, because ruling A keeps the light yellow wherever the evidence is
  inconclusive, and any later reading may already include part of the release; reply to
  overrule. The cost is false yellows: two listed models holding VRAM leave all their
  `size_vram` unplaced, which one GPU rarely meets and two GPUs fail. Nor can a release
  on one device show that another, where nothing listed held memory, isn't still holding
  an expired runner's; like a runner that exits while online, that is outside what
  `/api/ps` and the reading see. Counting Ollama's runner processes per device would let
  each listed model be credited: a follow-up, as it changes the status contract.

Unconfirmed, the window goes on: `/api/ps`
and the GPU are read again each `QUIET_POLL_S` until the 15 s close, and then the pass
records the result the deadline paragraph gives: `unload failed: GPU memory not confirmed
free: <why>` if the close came in the sleep just after a GPU reading that is read again
(`unavailable`, a transition, an estimated share, Ollama holding memory, or memory not yet
back or not shown back: that reading's reason stands, since it was complete; a reading the
close cuts off gives none), `not confirmed within 15 s` if it cut off a later read or any
other sleep, and `still loaded
after 15 s: <models>` only for a list that named a model with no cut, and `not confirmed
within 15 s` for any other uncut close, including one whose GPU reading, of any source,
returned at or after the deadline and was discarded, and one whose window closed before
its first read; it is retried with the backoff. Separately, a `/api/ps` read that fails
uncut ends the pass at once with its own failure, before, at or after the close (the
deadline paragraph above, #331). Until a
pass records its result, the light shows the period's last recorded one: a failure from an
earlier pass (an unload's 404, an earlier window) shows through the next pass's window in
place of `unloading models` (#317 F1), except from the deadline on while the pass is still
in its window (a read still out, or a sleep between reads), when the light reads `unload failed: not confirmed within 15 s` until the pass leaves the
window and records its own result (the deadline paragraph above, #318). A reading
that answers after the window confirms nothing, and one taken before a `/api/ps` read that
ends past the window is not reported as the cause: the window's own `not confirmed within
15 s` is, or `still loaded after 15 s: <models>` if that late read listed a model, or
the read's own failure if it failed (#331). A switch built without a sampler (a unit test's) takes no reading; the lifespan
always gives the app's switch the app's sampler.

**A model deleted while it is loaded** (#306 F14). The sidecar serves `DELETE /api/delete`
while offline (ungated), and the pinned build's delete removes the manifest without expiring
the loaded runner; the generate handler looks the manifest up before its unload branch, so
the unload answers 404 while `/api/ps` still lists the model. The light stays yellow with
`unload failed: POST /api/generate for <model>: HTTP 404`, retried, until the runner
leaves: at the end of its keep-alive, or when the operator restarts Ollama, which is the
one way to free it under an indefinite keep-alive (the maintenance instructions in the
README say so). The runner leaving ends the 404 only; the next pass's empty list
then turns the light red only under the red row's confirmed-free rule, and the 404 reason
stays until that pass records its own result, or its window closes with the pass still
in it (above, #318): at once for a reading that can't prove a
release and returns before the deadline (one returning at or after it is discarded), and otherwise at the window's close, with the result the deadline paragraph gives
for a cut or an uncut close (#317 F1). Where that rule needs
a reading that can't prove a release (`auto` finding no probe, NVIDIA) the light stays
yellow with `unload failed: GPU memory not confirmed free: <why>`. Decided: no other unload is tried, because the pinned API has no request that
expires a runner without its manifest, and pulling or re-creating the model to unload it
would write to the model store during maintenance; reply to overrule. The same `ppe` test
captures this on the pinned build: a copy of the generation model, loaded, deleted, then
sent the unload, answers 404 and stays listed until its keep-alive ends.

### 2.4 The `control` scope (#131)

- **`Scope.CONTROL`**, written `control` in `[[keys]]`, the contract's enum and `seriatim-node
  keygen --scope control`.
- **What each scope may use:**

| route | needs | `infer` | `control` | `admin` |
|---|---|---|---|---|
| `GET /seriatim/health` | none | yes | yes | yes |
| `GET /seriatim/status` | any key | yes (redacted) | yes (redacted) | yes |
| `POST /seriatim/admin/offline`, `/online` | `control` | no | yes | yes |
| gated and ungated `infer` routes | `infer` | yes | **no** | yes |
| `admin` routes, unknown endpoints | `admin` | no | no | yes |

- `allows(have, need)` gains two rules: `need` `control` → `have` is `control` or `admin`;
  `need` `ANY_KEY` → any scope. `need` `infer` stays `have` is `infer` or `admin`, so
  `control` never reaches Ollama. `ANY_KEY` is internal: no key has it, `[[keys]]` and
  `keygen` refuse it, and the contract writes it as `x-seriatim-scope: any`. The 403's
  message names the scope the route needs.
- **Redaction:** a `control` key gets status's `infer` view (REQ-5): `admin_state`'s
  `reason` and `changed_by` are null. `status.py` has never had to do this, because the
  staged state is all nulls, so S4c-2 builds it. The switch's own 200 is redacted by the
  same rule. Decided, because it is the same `AdminState` document and one rule is
  simpler; a `control` caller knows the reason it sent. Reply to overrule.

### 2.5 Reporting other programs' memory (#134)

- **Per device**, S4b's report gains `other_used_bytes = used_bytes - ollama_used_bytes`
  (floored at 0), null where `ollama_used_bytes` is null (attribution unavailable) and on
  Apple, where other programs' memory can't be attributed (REQ-16).
- **The `online` response** (`OnlineResult`) is the `AdminState` plus `gpu`: per device
  `{index, other_used_bytes, total_bytes}` and the sample's `measured_at`. After the commit
  point (or, for a no-op `online`, once the no-op is decided), `online` awaits
  `CapacitySampler.fresh()` and reports that sample. A probe that fails, or a node with no
  capacity probe, gives `gpu: null` with `gpu_error`. On Apple the report has no device
  rows (REQ-16), so `gpu.devices` is empty. Decided: a fresh sample, because the sampler
  measures only when asked, so its last sample can be hours old and taken before the
  other program started, which is the case #134 exists for. The commit is not delayed;
  only the 200 waits for the probe. Reply to overrule.
- **`CapacitySampler.fresh()`** (new in `capacity.py`, S4c-3a) returns the document of a
  measurement that started after the call. `get()` can't do this: it returns the cached
  document for up to 5 s and joins a measurement already running, either of which may
  have started before the commit.
  - **The measurement number.** The sampler numbers its measurements 1, 2, 3, … as
    `_start` begins them. `_Run` and the cache carry the number of the measurement behind
    them. A document no measurement produced (the held thread's `TIMED_OUT`, a thread
    that could not start) carries 0. `fresh()` reads the last number `n` when it is
    called. Everything runs on the one event loop, and `online` calls it after
    publishing, so a measurement numbered above `n` started after the commit. A counter
    rather than a clock reading, because instants from two injected clocks, or two
    readings in one coarse tick of Windows' `monotonic`, can't order the start against
    the commit.
  - **Then, repeatedly, the first rule that applies:**
    - a cached document numbered above `n` is returned;
    - a running measurement numbered above `n` is joined, as `get()` joins one. So
      `online` calls share one new probe only when they read the same `n`, which happens
      only when both were called while an earlier measurement ran and both awaited it
      (a call that finds nothing running starts its probe before any other call runs). A call that
      reads `n` after another call's new measurement has started finds that measurement
      numbered `n` or below, since it began before this call's commit: the next rule
      awaits it, and the call then starts its own. Sharing never weakens the
      after-the-call rule;
    - a running measurement numbered `n` or below is awaited within its `give_up`,
      because the sampler runs one probe thread at a time, and then the rules are tried
      again. If it passes its `give_up`, it is given up on as `get()` does (`_give_up`),
      so the thread is held. If it was given up on while awaited (by another call, or
      by its own late hand-back, which `_finish` records as the timeout), `fresh()` returns
      that `TIMED_OUT` and starts no second probe;
    - a held thread gives the `TIMED_OUT` document, as `get()` does, and `online` answers
      `gpu: null` with `gpu_error`;
    - otherwise a new measurement starts, as in `get()`. A thread that can't start gives
      its failure document.
  - **Each run keeps its own document.** `_Run` holds the document its waiters get: its
    sample, set by `_store` before the log line, or its `TIMED_OUT`. A joined call returns
    that, not the cache, which a later call may have replaced (a thread that could not
    start) before the joined call resumes.
  - **The bound:** the wait is at most two of the probe's `timeout_s + GRACE_S`, one for
    the earlier measurement and one for the new one.
  - **Unchanged:** `fresh()`'s result is cached by `_store`, so a `get()` within 5 s
    returns it. `get()` keeps its cache age, its sharing of a running measurement and
    its held-thread rule (REQ-16, TD-slice-4b).

  Decided: wait for the earlier measurement rather than start a second thread beside it,
  because S4b allows one probe thread at a time and a second would double the load on a
  probe that may already be slow. Reply to overrule.
- **The warning:** `online` logs a `WARNING` naming each device whose `other_used_bytes` is
  above `OTHER_USE_WARN_SHARE` of its `total_bytes` (default 0.10, 0 to 1): one
  `gpu_other_use` line per device, with its `index`, `other_used_bytes`, `total_bytes` and
  the `share`. A null figure is never warned of. Health is unchanged (REQ-16's Phase 1 rule).
  The change has committed by then, so a warning line that fails to write (a closed stdout)
  is dropped, the next device's line is still attempted (a stdout that stays closed drops
  that one too), and the 200 still goes out with its report.
- **Where it runs (S4c-3b).** The route (`app.py`'s `_online_gpu`) calls `fresh()` once
  `set_online` has returned without an error, so after the commit or the no-op; a 500
  carries no `gpu`. Decided: the dispatcher, not `AdminSwitch`, because the dispatcher
  already owns the sampler and the switch needs none until the unloader (S4c-3c); reply to
  overrule. A request cancelled while it awaits the probe has already committed, so it
  writes its one `cancelled` line (§2.6), which, if it can't be written, is dropped so the
  task still ends with its cancellation (#301 F3).

### 2.6 The switch routes' bodies and log lines

- **The body is read before the admin lock is taken,** so a slow client never holds the
  lock. It is capped at the smaller of 4 KiB and REQ-20's configured
  `SERIATIM_NODE_MAX_BODY_BYTES` (413 `BODY_TOO_LARGE`; #237 F24) and read within the timeout the
  Seriatim routes already use for a body (408), both as the contract lists for these
  routes. Invalid JSON, a non-object, an unknown key, or a non-string, non-null `reason`
  → 400 `BAD_REQUEST_BODY`.
- **The access line.** `_seriatim_route` (`app.py`) writes `method="GET"` and maps any
  status but 200 and 503 to `internal_error` at `ERROR`. S4c-2c handles the switch in the
  dispatcher instead, beside the auth refusals, so its lines carry the request's method:
  400, 408 and 413 are `rejected` at `INFO`, 500 is `internal_error` at `ERROR`, and a
  200 is `ok` at `INFO` (the change itself has its own `WARNING`, §2.2). A request whose
  task is cancelled (asyncio's `Task.cancel()`, as a shutdown does) while its body arrives
  or during the write writes one line too, since the write may still have committed
  (§2.2): `cancelled` at `INFO`, `status: null`, with the bytes it received (#237 F2). If
  that line, or the line of an answer cancelled while it is sent (below), can't be written
  (a closed stdout), it is dropped and the cancellation is re-raised, never the write's
  error (#301 F3). A
  client that disconnects while its body arrives (`http.disconnect`) gets no answer and
  changes nothing: the switch is never called, and the line is `client_disconnect` at
  `INFO`, `status: null`, with the bytes read so far (#237 F19). A
  cancel scope's cancellation is held off by the shield only while the switch persists
  and publishes. Still pending when the shield exits, it lands at the task's next real
  checkpoint (#237 F13). The shield lets the write attempt finish; it does not make it
  succeed: whatever the attempt publishes (the new state after `Written` or either
  `FailedAfter`, nothing after `FailedBefore`, §4) is published before the cancellation
  lands (#237 F16). An `online` that returns without an error awaits its probe (`fresh()`,
  §2.5) before it sends: a cancellation still pending then lands while `fresh()` awaits a
  measurement, before any `send`, so the line is `cancelled` at `INFO`, `status: null`,
  nothing is sent, and the change stays committed (S4c-3b). What follows applies to a call
  that reaches its answer's send: `offline`, an `online` whose write fails (its 500), and
  an `online` whose `fresh()` returns without awaiting (`TIMED_OUT` for a measurement past
  its give-up instant or a thread still held, or a thread that can't start). If the server's `send`
  yields before sending (a write-paused transport), that is the answer's send: the line
  is the answer's own (an `ok`/200 or the 500's) with `client_write_failed: true`, though
  the client may have received no bytes of it, as below. If it doesn't (uvicorn with an
  unpaused transport), the answer is sent whole and logged as usual, and the cancellation
  lands after the route. A cancellation while the answer (the 200 or an error) is being sent keeps that
  answer's outcome and status and marks `client_write_failed` on the same line (L2, ruled
  on #60; #237 F7), and is raised again. The same holds for every ungated reply
  (`reply`) and every refusal before a slot (the proxy's `_refuse`, which sends the
  `NODE_OFFLINE` 503). An `infer` key's
  403 is auth's refusal and keeps auth's `forbidden` outcome (TD-slice-2 §2.4). A gated
  request refused by the switch logs `outcome: offline` at `INFO`, as the exposure
  refusals log `exposure` (REQ-22).

## 3. Request flow

The proxy's synchronous refusal step (TD-slice-4a §2.4, `proxy.py` "the exposure refusal,
then admission") gains one check in front, with no `await` between them. A declared body
over the limit is still refused with 413 `BODY_TOO_LARGE` before this step (`proxy.py`, as
S1 built it), so it comes before `NODE_OFFLINE` too.

1. `switch.offline` → 503 `NODE_OFFLINE`, `X-Seriatim-Gate: refused`, before the body;
2. the exposure refusal (S4a);
3. `Starting` → `NODE_STARTING`;
4. `Busy` → `GPU_BUSY`.

Gated admin requests (`/api/create`, unknown endpoints) pass the same step, so they get
`NODE_OFFLINE` too. Ungated requests never reach it, so pulls and the `infer` reads are
served while offline.

At startup, `AdminSwitch.start()` runs before the server accepts a connection (in the
lifespan, before the gate is published to the proxy), so no request is admitted on a state
not yet read.

## 4. Error mapping

| case | answer |
|---|---|
| new gated request while offline | 503 `NODE_OFFLINE`, `retryable: false`, `replay_safe: true`, `X-Seriatim-Gate: refused` |
| reason too long, empty, non-printable; a body on `online` | 400 `BAD_REQUEST_BODY` |
| an `infer` key on the switch | 403 `FORBIDDEN_SCOPE` |
| a `control` key on any Ollama route | 403 `FORBIDDEN_SCOPE` |
| a switch body over 4 KiB or the configured REQ-20 limit; not read in time | 413 `BODY_TOO_LARGE`; 408 |
| `FailedBefore` (including a missing state directory in production, and `online` into a directory the ownership check refuses) | 500 `INTERNAL`; file and memory unchanged, except a directory refused after the write (#243 F1): memory unchanged, the file may say online, `persisted` cleared. The error is `NO_DIRECTORY`'s install instruction for a missing or vanished directory (also when a failed write's cause follows it); otherwise, while the switch is still `persisted`, that the state could not be written and the node stays as it was; and when it is not (a refusal after the rename, an earlier change held in memory only or after a `FailedAfter`, or a fail-closed start), that the node stays as it was but its saved state may not match, so a restart may not keep it, and to put the directory right and re-send `online` or `offline`, whichever the node should be, before any restart (#237 F15) |
| `FailedAfter` (the directory fsync; Windows: the move failed after the rename) | 500 `INTERNAL`; memory takes the new state, not `persisted`; `ERROR` that it may not survive a power loss. The error says the change took effect but may not survive a power loss, and that re-sending is safe |
| `FailedAfter(written=False)`: `offline` refused by the ownership check, before the write (nothing written), after a write that failed before the rename (nothing written, #243 F4), or by the second check after the rename (the file may hold the offline, but a refused directory is no record to rely on) | 500 `INTERNAL`; memory takes the new state in a new epoch at revision 0 (#243 F9), not `persisted`, so the next call writes again; `ERROR` "in memory only, not persisted". The error says `offline` took effect in memory only, and to put the state directory right and re-send `offline` before any restart (the route knows it as the one changed result at revision 0; #237 F12) |
| unload or `/api/ps` failure | no HTTP answer; light yellow with `unload failed: <error>`; `WARNING` when it first appears or changes |

## 5. Behaviour fixed in this TD

- The light is derived on every read from the published state, the gate's slots and the
  unloader's last result; it is never persisted, so a restart recomputes it.
- `online` never loads anything and never waits for the unloader.
- `offline` returns at once (from online, the 200 carries a yellow light); it never waits
  for the drain or the unload.

## 6. Configuration

| setting | default | rule |
|---|---|---|
| `SERIATIM_NODE_STATE_DIR` | the OS's directory (REQ-19a) | test mode only; set outside test mode, startup exits 2 |
| `SERIATIM_NODE_UNLOAD_RECHECK_S` | 30 | 5 to 3600; outside it, startup exits 2 (S4c-3d) |
| `SERIATIM_NODE_OTHER_USE_WARN_SHARE` | 0.10 | 0 to 1; outside it, startup exits 2 |

These are node settings, so they are REQ-23's rows. `QUIET_POLL_S` (1 s),
`UNLOAD_CONFIRM_S` (15 s), the unload timeout (10 s) and the switch body cap (4 KiB) are
constants, not settings. The switch's effective cap is the smaller of 4 KiB and REQ-20's
limit (§2.6).

## 7. SPEC and ADR changes (with the code)

Each lands in the PR whose code it describes (docs with code):

- **REQ-19a:** a missing state directory is recovered by the install step, not by a write,
  in production (S4c-1, §2.1); the ownership check's rule (S4c-1); the no-op rule after
  `FailedAfter` (S4c-2); the traffic light, the unload on offline and its re-check,
  `cleared_at` (S4c-3c); the `control` scope on the switch (S4c-2a).
- **REQ-12b, REQ-57, REQ-58 (the PPE's part):** the PPE's state volume and its
  `init-state` (S4c-1).
- **REQ-5, REQ-14, §6.1a:** the `control` scope and its column (S4c-2a).
- **REQ-7:** the sidecar's own unload requests to Ollama are named, and are not client
  bodies (S4c-3c).
- **REQ-16, REQ-17:** `other_used_bytes` (S4c-3a); the `online` response's `gpu` (S4c-3b).
- **REQ-23's settings rows:** the three settings of §6, each with the PR that reads it.
  §7.9 (repository settings) needs no change.
- **ADR-001 §10's S4c row:** its scope gains the unload and the light in S4c-3c, with
  README's maintenance section (#306 F7); the added test IDs (AS21–AS34, P13) in S4c-4.
- **`.env.example`:** `SERIATIM_NODE_UNLOAD_RECHECK_S` with its default.
- **The contract:** `AdminState.light`, `light_reason`, `cleared_at`; `OnlineResult`; the
  `control` scope; `other_used_bytes`.

## 8. Tests to write (exact)

| id | test | REQ |
|---|---|---|
| AS1 | offline: a new gated request gets 503 `NODE_OFFLINE` with `X-Seriatim-Gate: refused`, before its body is read (a body that never arrives); a request admitted before the switch finishes with 200; after `online`, a gated request is admitted again (online restores) | 19a |
| AS2 | ungated `infer` routes, ungated `admin` routes (an admin pull through the fake) and `/seriatim/*` are served while offline | 19a |
| AS3 | barrier: a stub gate records `switch.offline` and the published revision at each `try_acquire`; gated requests and `offline` calls are interleaved at every `await` of the commit path (each `Fs` step paused in turn). Every request admitted carries a revision before the commit, and every request after the commit point gets `NODE_OFFLINE`; none is admitted with `offline` true | 19a |
| AS4 | concurrent `offline` and `online` (50 interleavings): memory, file and `revision` agree when all have finished | 19a |
| AS5 | precedence: offline beats exposure, `NODE_STARTING` and busy, including during the startup quarantine; `online` during the quarantine or a drain shortens neither | 19a, 12a |
| AS6 | persists across restart: offline, restart, still offline with the same epoch and revision | 19a |
| AS7 | first write and replacement, each with a fault injected before the rename (open, write, fsync, replace) → 500 `INTERNAL`, file and memory unchanged, no temporary file left | 19a |
| AS8 | a fault after the rename (directory fsync; Windows: the move fails with the temporary file gone), for a first write and for a replacement separately → 500 `INTERNAL`, memory takes the new state, `ERROR` logged; the same call re-sent writes again (fsyncs) and answers 200 | 19a |
| AS9 | a kill during the write (a child process killed after the temporary file's fsync and before the rename) → restart reads the old state | 19a |
| AS10 | unreadable file (bad JSON, a wrong type, the zero epoch, an extra key, a `since` that is not RFC 3339 UTC) → offline, `state file unreadable`, new epoch, revision 0, `ERROR` | 19a |
| AS11 | missing file → offline, `state file missing`, new epoch; missing directory → the same | 19a |
| AS12 | Linux: the state survives an emptied tmpfs lock directory between runs | 19a, 12b |
| AS13 | `init-state`: creates an online state with a new epoch; a valid file is left unchanged (exit 0, says so); an unreadable one is never overwritten (non-zero); a refused parent chain (POSIX, production mode) fails before anything is created, leaving no state file (#260) | 19a |
| AS14 | cancellation: the calling task is cancelled (by a cancel scope, and by repeated asyncio `Task.cancel()`) while a fake `Fs`'s fsync blocks during an `offline` call; once the fsync is released, the live process's published state equals the file (before any restart), and the admin lock is free, and was held until the publish | 19a |
| AS15 | a crash between persisting and publishing → the next start reads the new state | 19a |
| AS16 | recovery: after corruption, `online` reports revision 1 in a new epoch, and so does `offline`, staying offline; in test mode a missing directory is recreated (mode 0700); in production mode (a fake `Fs` whose parent refuses the create) a missing directory gives 500 naming the install step, and the node stays offline; a directory the ownership check refuses before the write is never written: `online` gives 500 and the node stays offline, `offline` gives 500 and takes effect in memory in a new epoch at revision 0, each re-send another, so an ordinary restart after the directory is put right reads a different epoch (#243 F9), and either succeeds once the directory is put right; the same refusal when the directory's mode changes during the write (the second check, #243 F1), though the file may then already hold the new state (#243 F11), including after test mode creates it, when another valid directory is swapped in at the path during the write (after the rename, or before the write with the original put back), and when it can no longer be found or looked up after the rename; a refused `online` after the write clears `persisted`, so re-sending `offline` writes; production answers a missing directory from one lookup, never writing a directory created after it; a directory that can't be looked up (a parent denying traversal) is refused, not missing: `offline` takes effect in memory, `online` changes nothing (#243 F2); a mode change while the written file is read back refuses `online` (#243 F1, round 4); a write that fails before the rename into a directory refused since the first check is that refusal, so `offline` takes effect in memory, while the same failure in a directory that passes changes nothing (#243 F4); a short read of an intact written file is no refusal (#243 F5); a state file restored, removed, or rewritten in place so its size or timestamps change, during the read-back refuses `online` (#243 F10; a same-size rewrite within one timestamp tick is REQ-19a's residual window, #243 F18); a directory gone at the pre-write check (at its existence lookup or its ownership lookup), during the write or after a failed write, though found by the first lookup, answers `NO_DIRECTORY` (keeping the write's error if it failed) and an online node stays online after `offline` (#243 F17); a late refusal after a failed directory fsync keeps the fsync's error (#243 F12) | 19a |
| AS17 | idempotence: a repeated `online` writes nothing and keeps `revision`; a repeated `offline` with another reason replaces `reason` and `changed_by`, keeps `since`, increments `revision`; after a fail-closed start every call writes | 19a |
| AS18 | gated admin (`/api/create`, an unknown endpoint) → `NODE_OFFLINE`; ungated admin served | 19a, 5 |
| AS19 | slow fsync (a fake `Fs` blocking 2 s) during `offline`: ungated requests and the admission check keep answering within 500 ms | 19a |
| AS20 | an `infer` key → 403; a reason of 201 characters, empty, with a control character, a line break, U+00A0, a format character (U+200B), a non-string reason, invalid JSON, an unknown key → 400; a reason of 200 characters, an accepted letter, accent and symbol, no body, `{}` and `{"reason": null}` → 200; a body on `online` → 400; a body over 4 KiB → 413; with the REQ-20 limit at 1024, a 2048-byte body, declared or chunked → 413 and the state unchanged | 19a |
| AS21 | `control` scope: offline and online → 200; status → 200, redacted as `infer`; health → 200; every gated and ungated Ollama route and every `admin` route → 403 `FORBIDDEN_SCOPE` | 5, 14, #131 |
| AS22 | `keygen --scope control` prints a key the keyring accepts as `control`; `[[keys]]` with `scope = "control"` loads; an unknown scope is still refused | 14, #131 |
| AS23 | the light: green online; offline with a held slot → yellow `jobs finishing`; the slot ends → yellow `unloading models` → red with `cleared_at` once `/api/ps` reads empty and the GPU is confirmed free by §2.3's rule: the empty list suffices, with no reading taken, on macOS (so a failed Apple read can't hold it, #306 F21) and with `SERIATIM_NODE_CAPACITY_PROBE=cpu-only`, whatever a reading would say (#313); otherwise a GPU reading after it must show the memory free (`apple-metal`), and until one does the light stays yellow: `auto`'s `none` (no probe found, #313), a pinned `none` (#317 F2), NVIDIA's `none` hiding every GPU (the reason gives its warning, not a missing probe, #317 F1), an `unavailable` or failed probe, or another source → `unload failed: GPU memory not confirmed free: <why>`, never red (#306 F13); on NVIDIA (#310) red only once a reading after the empty list proves a release measured in the period by §2.3's rule, with a test for each case it lists: yellow for a runner expired before the baseline, no release measured (an empty first list, a restart, a pending release from an earlier period, CPU-only models), a new allocation after the list empties, reloads and changed listings (measured again), models listed in the window or by the re-check (measured and kept), `online` cutting a measurement or an unload off, estimated shares, failed baselines (until a restart), unplaced memory, one runner's share covering another's, a listing read again (nothing added), a same-name replacement after a listing that gave no size for it (its rise added), a runner that left a nonempty listing and came back (added again, also when the shrunken listing is not measured in the window, #373), against an equal-sized runner with another name (its rise added) or the same name after a reading with no share (its rise added too, #373), a share first seen after a listed runner (its rise added, though the same size) and read again (nothing added), growing after a share the target covered (its whole rise added, the run having added nothing before it, #380 F1), successive larger shares (each adds only its rise less the run's total added, #379), and a first share on one device after another device's (its rise added, #375), a zero on one device beside another's share, and a reading that omits a device (nothing ended there, #373), with the fresh target as a floor (#373), a baseline reading over its device's total (read again, any device count, #364: a valid retry within the three attempts supplies the baseline and the release is then measured; three invalid attempts fail the baseline, which keeps the light yellow until a restart), and a confirmation sample over its device's total (no target saved, #344), an empty first read on a retry (#374), a first measured rise after an unmeasured listing, in the window too (#377), an unknown size beside a known runner (#378), a dropped failed baseline's listing, a share read with a CPU-only listing; red for a confirmed release, a reload whose reading shows the earlier target, and a measured unload after a failed baseline Ollama refused (4xx). A GPU reading before a read ending past the window is not the reason; a model still listed for under 15 s stays `unloading models`; then online, a model loaded, and offline again → yellow at once, never the earlier red; a new offline period never inherits the last one's confirmation deadline, though that period's read is still unwinding (#306 F11) | 19a, #133 |
| AS24 | unload requests: one `POST /api/generate` `keep_alive: 0` per model listed, no prompt, an embedding model too, never `/api/embed`; they never call `try_acquire` and never take a slot; no access line | 19a, 7, #133 |
| AS25 | a failed unload or `/api/ps` read, and a model still listed after 15 s → yellow `unload failed: <error>`, one `WARNING` (not one per retry), retried with the delay doubling to the re-check interval, `INFO` when it clears; health unchanged; every listed model is tried though one fails; a `/api/ps` body §2.3 calls unreadable is never red; an encoded answer is refused unread; a read answered after the 15 s window is no confirmation; a failed red re-check waits the delay before its retry (#306) | 19a, 18, #133 |
| AS26 | red, then a model appears in `/api/ps` → yellow and unloaded again at the re-check; before the re-check, a status read whose `/api/ps` read began under red listing it → yellow `unloading models`, and an immediate `offline` too, never red beside a nonempty `loaded_models`, and still yellow after the model goes until the re-check confirms again by §2.3's rule (a GPU reading; on macOS or with `cpu-only`, the empty read alone); the mark is taken as the `/api/ps` read begins, so a red reached after status starts but before that read is dropped (#316 F1); a red reached while the read was out → that answer yellow, the red kept, and the next empty read shows it with its original `cleared_at`; an empty or failed read → unchanged (#314) | 19a, #133 |
| AS27 | `online` during the unload cancels it and turns green; nothing is loaded by `online`; a stuck slot keeps the light yellow `slot stuck`, and the models are still unloaded | 19a, #133 |
| AS28 | a restart while offline: yellow through the quarantine, never red before `/api/ps` is read | 19a, 12a, #133 |
| AS29 | `online`'s `gpu`: a fresh sample is taken after the commit (a replayed probe; the state is committed even while it runs). With an unexpired cached document from a status read just before the commit, a new probe runs and its sample is reported; with a measurement started before the commit still running, it is awaited and a second probe reports; if that earlier measurement passes its `give_up`, `gpu: null` with `gpu_error` and no second probe; two `online` calls made while one earlier measurement runs (both read the same `n`) share one new probe started after it, and only one probe runs at a time; an `online` call made after another call's new probe has started awaits that probe and then gets its own (two probes in sequence, never two at once), and each call reports a measurement started after its own call; a no-op `online` also reports a fresh sample; a held thread gives `gpu: null` with `gpu_error`; a later `get()` within 5 s returns `fresh`'s sample (`get()`'s cache rules are unchanged). Also per-device `other_used_bytes`, null where attribution is unavailable; Apple → `gpu.devices` empty; a device above the share → `WARNING`, and a `WARNING` line that can't be written still gives the 200 with its report and the node online, and the next device's line is still attempted; a failed probe or no probe → `gpu: null` with `gpu_error` | 16, 19a, #134 |
| AS30 | status's capacity carries `other_used_bytes` per device, validated against the contract | 16, 17, #134 |
| AS31 | health while offline: 503 `status: offline`, `offline_admin` last in `reasons`; with Ollama down as well, both reasons in REQ-18's order; no reason text in the body | 18, 19a |
| AS32 | redaction: with an `infer` key and with a `control` key, status's `admin_state` carries `reason` and `changed_by` as null; with a `control` key, the switch's 200 carries them as null too (an `infer` key gets AS20's 403 on the switch); with an `admin` key, status and the switch's 200 show both | 5, 17, 19a, #131 |
| AS33 | logging: each committed change logs one `WARNING` with the key id, the reason and the previous state; a no-op logs none; the switch's access line carries the request's method: 400, 408 and 413 are `rejected` and its 403 `forbidden`, at `INFO`; a 200 is `ok` at `INFO`; a 500 is `internal_error` at `ERROR`; a request whose task is cancelled directly (`Task.cancel()`) while its body arrives (nothing committed) or during the write (which may have committed) writes one `cancelled` line at `INFO`, `status: null`, with the bytes it received; a client that disconnects while its body arrives gets no answer, no change, and one `client_disconnect` line at `INFO`, `status: null`, with the bytes read so far (#237 F19); a request cancelled while its answer is sent keeps its status's outcome and marks `client_write_failed` (L2), and a cancel scope's cancellation during the write, which the shield holds until the write attempt finishes and whatever it publishes is published (nothing after `FailedBefore`, the new state otherwise, #237 F16): with a `send` that yields first the line is the answer's with `client_write_failed` and nothing sent, while with one that doesn't the answer is sent whole and logged as usual (#237 F13); an `online` that succeeds awaits its probe before its send: when `fresh()` awaits a measurement, a cancellation still pending lands there whatever `send` would do (one `cancelled` line, `status: null`, nothing sent, the node online), and when it returns at once (a thread still held, a measurement past its give-up instant, a thread that can't start) the send rules above apply (S4c-3b); a line that can't be written while a cancellation propagates (the `cancelled` line, or an answer's with `client_write_failed`) is dropped and the task still ends cancelled (#301 F3) (§2.6) | 19a, 22 |
| AS34 | settings: `SERIATIM_NODE_STATE_DIR` outside test mode, a re-check of 4 or 3601, a share of -0.1 or 1.1 → startup exits 2; the ownership check: a parent with group write and no sticky bit, a directory with group bits, a directory that can't be looked up (a parent denying traversal; it was `state file missing` before #243 F2) → starts offline, `state file unreadable`, `ERROR` naming the path | 19a, 23 |
| P13 | PPE (the unload form's capture, straight to Ollama, runs from S4c-3c in `test_ppe_unload.py`, with a model deleted while loaded answering the unload 404 and staying listed until its keep-alive ends (#306 F14); the rest in S4c-4): offline through the sidecar with a model loaded → `NODE_OFFLINE` for a chat (a generate), a pull served, `/api/ps` is empty (a generation model and an embedding model) and the light is yellow with `unload failed: GPU memory not confirmed free: no proof of release from 'none': …` (the PPE runs the real `auto`, S4b-R1, which finds no probe there; red on `cpu-only` is AS23 and AS26 over HTTP, #313. Decided: keep S4b-R1's `auto` rather than set `cpu-only` in compose, because the PPE then reports what an unconfigured CPU-only node does; reply to overrule); a restart stays offline; `cleared_at` is null on every offline status read, on the switch's own `offline` and `online` answers and on the final green status (#385 round 5); the two model loads wait for the slot's release between them (§8.6 of TD-slice-1); `online` → green | 19a, #133 |

AS16 also covers #237 F15 (and F18): two 500s say the saved state may not match,
rather than that the node stays as it was. One is `online` refused after the rename,
from a persisted offline: the node stays offline while the file may say online. The
other is `online` refused after an `offline` held in memory only. In both, `offline`
re-sent once the directory is put right gets 200 and writes over the online file.

TD-slice-2's A6 (the 401 matrix) also sends the switch's two `POST`s, with no key and
with a wrong key, and the switch's state is unchanged after them (#237 F25).

### 8.1 Quality gates

As every slice: combined and branch coverage at 80% or more, mutation at 75% or more in
REQ-61's scope (#240: on a PR, the changed functions and methods of the node modules; on
a push to main, the changed modules whole), `td-test-ids` green, `pr-size` under its limit. Each PR quotes the CI
output in its body.

## 9. Delivery: the S4c PR series

Each PR branches from `main`; none is stacked.

| PR | what | IDs |
|---|---|---|
| S4c-0 | this TD (docs only) | none |
| S4c-1 | `state.py`, `init-state`, the state directory setting and ownership check; the PPE's state volume per node, in Docker's own storage, with `ppe up` running `init-state` when it creates one or finishes one an interrupted or failed `up` left, and leaving an initialised one alone; `up` creates the containers with none started, runs `init-state` in the one-off first-init container (`seriatim-ppe-first-init`), and only then starts them, so no sidecar runs and no admin write lands between `init-state`'s check and its write (#284); `up`, `down` and `purge` hold the daemon's PPE lock and pin their endpoint; SPEC §8.3 gives the rules, the one PPE exception to REQ-19a and the lock's limits (#250); so that S4c-2's startup read finds an online state and P1–P12 keep passing | AS7–AS13, AS34 (its state-directory part) |
| S4c-2a | the `control` scope (§2.4): `Scope.CONTROL` and `ANY_KEY`, `allows`, the keyring, `[[keys]]` and `keygen --scope control`, status needing any key, the 403 naming the scope a route needs, the contract's scope values, REQ-5, REQ-14 and §6.1a, §6.2's text; AS21's part that needs no switch route (a `control` key refused on every Ollama route, reading status and health) is tested here under AS22 | AS22 |
| S4c-2b | `admin.py`'s switch alone (§2.2, no unloader yet), REQ-19a's SPEC text for it | AS4, AS6, AS14, AS15, AS17; the switch's half of AS7, AS8, AS10, AS11, AS16, AS33 |
| S4c-2c | the switch wired in: the routes and their bodies (§2.6), the refusal step (§3), the startup read in the lifespan, status, health and redaction; REQ-22's `offline` outcome | AS1–AS3, AS5, AS18–AS21, AS31, AS32; completes AS7, AS8, AS10, AS11, AS16, AS33 |
| S4c-3a | `other_used_bytes` in the report, the contract and REQ-16's text; `CapacitySampler.fresh` and its measurement numbers (§2.5) | AS30; AS29's sampler half |
| S4c-3b | the `online` report (`OnlineResult`, its `gpu` from `fresh`), the warning and `SERIATIM_NODE_OTHER_USE_WARN_SHARE`, their SPEC text | completes AS29; AS34's share part |
| S4c-3c | the light, the unloader (its re-check every 30 s, a constant), their SPEC text, README's maintenance section and ADR-001 §10's S4c scope; `OnlineResult` gains `light`, `light_reason` and `cleared_at` with `AdminState` (it repeats `AdminState`'s fields, `additionalProperties: false`) | AS23–AS28 |
| S4c-3d | `SERIATIM_NODE_UNLOAD_RECHECK_S` (§6) in place of S4c-3c's constant, its REQ-23 row and `.env.example` line; split from S4c-3c (#306) to keep `pr-size`'s 15 files | completes AS34 (its re-check part) |
| S4c-4 | the PPE's P13 in `test_sidecar.py` (after P12, before P11 and P7, which restart node-a), ADR §10's row, SPEC §8.3's suites line, `Enforced: yes`. **Done** | P13 |

An ID split between PRs is marked by each PR that tests a part of it and completed only by
the last: AS29 is marked by S4c-3a and completed by S4c-3b; AS34 is marked by S4c-1 (the
state directory) and S4c-3b (the share), and completed by S4c-3d (the re-check). In
S4c-1, AS9–AS11 test `state.load`'s result (`Lost` and its reason, a fresh epoch); S4c-2
adds their startup half (the node starts offline, the `ERROR`) to the same tests.

**S4c-2b is split again** (Decided in PR #232, reply to overrule): S4c-2b is
`AdminSwitch` alone (§2.2), and S4c-2c wires it in: the routes and their bodies (§2.6),
the refusal step (§3), the startup read in the lifespan, status, health and redaction.
S4c-2b marks AS4, AS6, AS14, AS15 and AS17, and the switch's half of AS7, AS8, AS10, AS11,
AS16 and AS33. S4c-2c marks AS1–AS3, AS5, AS18–AS21, AS31 and AS32, and completes AS7,
AS8 and AS16 (the 500 `INTERNAL`, naming the install step for a missing directory, and a
directory the ownership check refuses), AS10 and AS11 (the startup half through the app's
lifespan: a missing file, a bad file and a `since` the contract refuses each start the
node offline, and status's `admin_state` meets the contract) and AS33 (the route's
`rejected`, `ok`, `internal_error` and `cancelled` lines). The rows above give the split.

**S4c-3 is split in three** (Decided, reply to overrule), each PR well under `pr-size`:
S4c-3a and S4c-3b deliver #134 (other programs' memory), S4c-3c #133 (the light and the
unload). S4c-3a marks AS30 and AS29's sampler half: `fresh()` measures after the call
though the cache is unexpired, awaits a measurement begun before it and then takes its
own, times out with no second probe when that one passes its `give_up` or a thread is
held, and shares a new probe only between calls that read the same number, never two
probes at once; a later `get()` returns its sample. S4c-3b completes AS29 through the
`online` route. The recorded probe cases' `expected` documents predate
`other_used_bytes`: the tests check each device's figure against §2.5's rule and drop it
before comparing, rather than rewrite every recorded case (Decided, reply to overrule).

**S4c-2c's prep** (PR #243, split from #237 for `pr-size`; Decided, reply to overrule)
lands first: the switch's ownership re-check before and after every write (#237 F1, #243
F1), a lookup failure that is not absence treated as a refusal (#243 F2), a `since` the
state file must hold in the switch's own format (#237 F3), and `AdminSwitch.started`. It
adds the switch's refused-directory part of AS16 and the `since` cases of AS10, and
REQ-19a's SPEC text for the re-check. S4c-2c (#237) then carries the rest above.

**S4c-3c as built** (Decided, reply to overrule):
- **The capture of the unload form** (§2.3) runs in this PR, in the `ppe` job against the
  PPE's pinned Ollama with a generation model and an embedding model (the overseer's
  decision on #306, F2: the head that enables the unload carries its evidence). The PPE is
  the supported build, it needs no maintainer machine, and the GPU nodes load no models for
  a test. The rest of P13, through the sidecar, stays in S4c-4. The fake Ollama of
  AS23–AS28 answers as the capture found: one form, an embedding model included.
- **The light's reasons in order:** `jobs finishing`, then `unload failed: <error>`, then
  `slot stuck`, then `unloading models`. A failure shows before a stuck slot because it is
  the one the operator can act on.
- **The light is shown to every key,** `light_reason` included: it is the hand-over signal a
  `control` key waits on, and its errors name no more than `loaded_models` does.
- **The switch takes the gate and the upstream client in the lifespan,** after the proxy is
  built, and `run_unloader` starts in the app's task group with the exposure monitor.
- **The confirmation window bounds reads and sleeps together** (#306 F5; §2.3).
- **The switch's 200 carries the light read at its commit point** (#306 F8), before the
  unloader can run, so a fresh `offline` answers yellow (§5) even on a node that reaches
  red at once.
- **The NVIDIA proof of release was #310** (#306 F13, F18, F19; §2.3): S4c-3c withheld
  red on NVIDIA, since its PR was at `pr-size`'s limit; S4c-3c-2 (#310) added the proof.
- **`SERIATIM_NODE_UNLOAD_RECHECK_S` was S4c-3d** (#306 F7): `pr-size` left no room for
  the setting's files, so S4c-3c re-checked every 30 s as a constant; S4c-3d (#308) made
  it the setting, which the lifespan sets on the switch (§6).

## 10. Questions for the maintainer

None in this revision. Every open point is recorded in place as "Decided"; reply on the PR
to overrule any of them. The ones most worth a look:

- §2.1: in production a missing state directory is recovered by the install step, not by
  a write (a SPEC change: the sidecar cannot create it under a root-owned parent);
- §2.3: a stuck slot keeps the light yellow (never red), though the models are unloaded;
- §2.5: the 200 to `online` waits for a fresh capacity probe (the commit does not);
- §0: no `?wait_s=` long-poll; a hand-over script polls status.
