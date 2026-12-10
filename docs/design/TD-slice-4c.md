# TD — Slice 4c: durable admin state, and handing the GPU over

**Status:** draft; Revision 1. **Date:** 2026-12-10. The design for ADR-001 §10's S4c row
(issue #39, part of #30), with the three GPU-sharing rulings that target this slice folded
in: #131 (a `control` key scope, option a), #133 (always unload on offline; the traffic
light) and #134 (report other programs' GPU memory on online, option b). #132 (offline
holds) was closed with no change.

Enforced: no

(The `td-test-ids` check, SPEC REQ-63, reads this line. S4c's code ships as the PRs in §9.
Each PR marks the tests of the IDs its §9 row gives it with `@pytest.mark.td("<ID>")`. The
**last** one, S4c-4, sets this line to `yes`, so from then on every ID of §8 must have a
passing test.)

**How to read this draft.** SPEC REQ-19a already fixes the switch, its persistence and its
tests (AS1–AS20) in detail, so this TD does not restate it: it says where each part lives,
how the parts meet the code S1–S4b built, and what the three rulings add. Every choice the
rulings and the SPEC left open is recorded as "Decided: X, because Y" in place; the
maintainer can overrule any of them by replying on the PR. §10 lists only what is a genuine
tie or a risk he must accept.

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
   its reason) and red (offline, no jobs left, models unloaded, the GPU free).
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
| 3 | `node/seriatim_node/auth.py` | `Scope.CONTROL`; `allows` gains the `control` rule (§2.4) |
| 4 | `node/seriatim_node/gate.py` | the two switch routes in the `control` scope; `/seriatim/status` in the "any key" requirement (§2.4); `Gate.quiet()` (§2.3) |
| 5 | `node/seriatim_node/proxy.py` | the admin check first in the synchronous refusal step (§3) |
| 6 | `node/seriatim_node/status.py` | `admin_state` from `AdminSwitch`; `STAGED_ADMIN_STATE` removed; `other_used_bytes` per device |
| 7 | `node/seriatim_node/app.py` | `NODE_OFFLINE`; health's `offline`; the switch's startup read before admission; `init-state` and `keygen --scope control` in the CLI; the unload worker in the app's task group |
| 8 | `node/seriatim_node/config.py` | `SERIATIM_NODE_STATE_DIR` (test mode only), `UNLOAD_RECHECK_S`, `OTHER_USE_WARN_SHARE` |
| 9 | `contract/openapi.yaml` | `AdminState` (`light`, `light_reason`, `cleared_at`), the `control` scope, `OnlineResult`, `other_used_bytes` |
| 10 | `ppe/` | `ppe up` runs `init-state` when it creates a node's state volume; P13 |
| 11 | tests (§8) | `tests/node/test_state.py`, `tests/node/test_admin.py`, additions to `test_http.py`, `test_auth.py` and `test_status.py` |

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
  characters or is the zero epoch, a negative revision, an `offline: false` with a reason)
  is unreadable. Decided: strict, because a half-valid file is the case fail-closed exists
  for; reply to overrule.
- **`write_atomic`** is REQ-19a's sequence word for word: recreate a missing directory with
  its mode (POSIX 0700) first; a temporary file `node-state.json.<pid>.<8 hex>.tmp`, opened
  `O_CREAT | O_EXCL`, mode 0600, written and fsynced; then `os.replace` and an fsync of the
  directory (POSIX), or a close, then `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING |
  MOVEFILE_WRITE_THROUGH)` through `ctypes`, retried up to 5 times 100 ms apart on
  `ERROR_SHARING_VIOLATION` or `ERROR_ACCESS_DENIED` (Windows). Its three results map to
  REQ-19a's outcomes: `Written`; `FailedBefore` (the temporary file is removed, nothing
  changes); `FailedAfter` (the directory fsync failed, or on Windows the move failed and
  the temporary file is gone, so the rename happened).
- **The OS seam.** `write_atomic` takes an `Fs` protocol (open, write, fsync, replace,
  fsync_dir, move_file_ex, exists, remove) whose real implementation is the default. Tests
  inject failures at each step through a fake `Fs`, so AS7 and AS8 need no real disk fault.
- **Ownership** of the directory on POSIX is checked at startup, not set: the service
  account owns it and every parent is owned by root (Linux) or `root:wheel` (macOS). A
  wrong owner is logged at `ERROR` and the state is treated as unreadable, so the node
  starts offline. Decided: check and fail closed, because a directory another account can
  replace defeats the durable state; the install scripts (S5, S6) set the ownership.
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
    def offline(self) -> bool                    # read by the proxy's synchronous step
    def view(self) -> dict[str, object]          # contract AdminState, with the light
    async def set_offline(self, reason: str | None, key_id: str | None) -> Result
    async def set_online(self, key_id: str | None) -> Result
    async def run_unloader(self) -> None         # in the app's task group (§2.3)
```

- **The admin lock** is an `anyio.Lock` owned by the switch, never the gate's lock.
- **A change** is: take the admin lock; compute the new state (or return the no-op);
  inside `anyio.CancelScope(shield=True)`, run `write_atomic` with `anyio.to_thread.run_sync`,
  then publish (assign `self._state`) in one synchronous step on the event loop; release.
  Admission (§3) reads `self._state.offline` synchronously, so publish and admission never
  interleave.
- **The no-op rule** compares the whole new state with the published one, `since` aside,
  and only while the published state was read from or written to the file. A fail-closed
  start's in-memory state is marked `persisted: False`, so every call writes.
- **Logging:** each committed change at `WARNING` with the key id, the reason and the
  previous state; a fail-closed start at `ERROR`; `FailedAfter` at `ERROR` saying the change
  may not survive a power loss.

### 2.3 The traffic light and the unload (#133)

**The light** is derived, never stored in the file:

| light | when | `light_reason` |
|---|---|---|
| `green` | `offline` is false | null |
| `yellow` | `offline` is true, and a slot is held, draining or stuck, or the models are not yet confirmed unloaded | `jobs finishing` (a slot held or draining), `slot stuck` (a stuck slot), `unloading models`, or `unload failed: <error>` |
| `red` | `offline` is true, every slot is free, and the last `/api/ps` read after the last unload listed nothing | null |

`cleared_at` is the RFC 3339 time the light last turned red, and null otherwise.

- **A stuck slot keeps the light yellow** with `slot stuck`. Decided, because a stuck slot
  means closing upstream was not proven (S1), so the GPU may still be in use, and red is a
  promise that it is free; a restart clears a stuck slot (REQ-12a). Reply to overrule.
- **The startup quarantine** counts as draining, so a node that starts offline is yellow
  (`jobs finishing`) until its quarantine ends, then unloads, then turns red. It never
  reports red before `/api/ps` has been read.
- **Health** does not change with the light: `offline` is health's one reason for an
  offline node (REQ-18), whatever its colour. A failed unload is not a health reason. That
  was the recommendation the ruling kept; the light carries the failure instead.

**The unload worker** (`run_unloader`) runs for the process's life:

1. While online, it waits on an `anyio.Event` that `set_offline` sets.
2. While offline and not red: every `QUIET_POLL_S` (1 s) it asks `Gate.quiet()` (every slot
   free; a new read-only method that expires drains as `slots()` does). Once quiet, it reads
   `/api/ps`; for each listed model it sends one unload; it then reads `/api/ps` again.
   Empty: red. Anything listed, or any call failing: yellow with `unload failed: <error>`,
   retried at the next poll.
3. While red: every `UNLOAD_RECHECK_S` (30 s) it reads `/api/ps`; anything loaded since (a
   local client on Ollama's loopback port) turns the light yellow (`unloading models`) and
   it unloads again.
4. `set_online` cancels the pass in progress (its cancel scope). An unload request already
   sent may still complete; that only frees memory early.

**The unload request** is the sidecar's own call to Ollama on the proxy's upstream client:
`POST /api/generate` with `{"model": <name>, "keep_alive": 0}` and no prompt, 10 s timeout.
An embedding-only model that Ollama refuses on `/api/generate` with a 400 is retried once
on `POST /api/embed` with `{"model": <name>, "input": [], "keep_alive": 0}`. It is not a
client request: it never passes the gate, never takes a slot and is not logged as an access
line (it is logged at `INFO` as `unload model=<name> result=<…>`). Whether both forms
unload every model type on the supported Ollama build is checked in the PPE (P13) and by a
capture before S4c-3 relies on it (#133's recommendation, point 4); a model type neither
form unloads is a finding for this TD, not a silent gap.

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

- `allows(have, need)` gains the rule: `need` `control` → `have` is `control` or `admin`;
  `need` `infer` → `have` is `infer` or `admin` (unchanged, so `control` never reaches
  Ollama); `need` "any key" → any scope. The 403's message names the scope the route needs.
- **Redaction:** a `control` key gets status's `infer` view (REQ-5's redaction), since it
  is not an admin key.

### 2.5 Reporting other programs' memory (#134)

- **Per device**, S4b's report gains `other_used_bytes = used_bytes - ollama_used_bytes`
  (floored at 0), null where `ollama_used_bytes` is null (attribution unavailable) and on
  Apple, where other programs' memory can't be attributed (REQ-16).
- **The `online` response** (`OnlineResult`) is the `AdminState` plus `gpu`: the latest
  sample's per-device `{index, other_used_bytes, total_bytes}` and its `measured_at`, or
  null when no sample exists. Decided: the latest sample, not a fresh probe, because a fresh
  probe can take seconds and `online` must commit at once; the sample's age is shown so the
  caller can judge it. Reply to overrule.
- **The warning:** `online` logs a `WARNING` naming each device whose `other_used_bytes` is
  above `OTHER_USE_WARN_SHARE` of its `total_bytes` (default 0.10, 0 to 1). Health is
  unchanged (REQ-16's Phase 1 rule).

## 3. Request flow

The proxy's synchronous refusal step (TD-slice-4a §2.4, `proxy.py` "the exposure refusal,
then admission") gains one check in front, with no `await` between them:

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
| `FailedBefore` | 500 `INTERNAL`; file and memory unchanged |
| `FailedAfter` | 500 `INTERNAL`; memory takes the new state; `ERROR` |
| unload or `/api/ps` failure | no HTTP answer; light yellow with `unload failed: <error>`; `WARNING` |

## 5. Behaviour fixed in this TD

- The light is derived on every read from the published state, the gate's slots and the
  unloader's last result; it is never persisted, so a restart recomputes it.
- `online` never loads anything and never waits for the unloader.
- `offline` returns at once (the 200 carries a yellow light); it never waits for the drain
  or the unload.

## 6. Configuration

| setting | default | rule |
|---|---|---|
| `SERIATIM_NODE_STATE_DIR` | the OS's directory (REQ-19a) | test mode only; refused otherwise at startup |
| `UNLOAD_RECHECK_S` | 30 | 5 to 3600 |
| `OTHER_USE_WARN_SHARE` | 0.10 | 0 to 1 |

`QUIET_POLL_S` (1 s) and the unload timeout (10 s) are constants, not settings.

## 7. SPEC and ADR changes (with the code)

Each lands in the PR whose code it describes (docs with code):

- **REQ-19a:** the traffic light, the unload on offline and its re-check, `cleared_at`
  (S4c-3); the `control` scope on the switch (S4c-2).
- **REQ-5, REQ-14, §6.1a:** the `control` scope and its column (S4c-2).
- **REQ-7:** the sidecar's own unload requests to Ollama are named, and are not client
  bodies (S4c-3).
- **REQ-16, REQ-17:** `other_used_bytes`; the `online` response's `gpu` (S4c-3).
- **§7.9's settings rows:** the three settings of §6.
- **ADR-001 §10's S4c row:** the added test IDs (AS21–AS30, P13).
- **The contract:** `AdminState.light`, `light_reason`, `cleared_at`; `OnlineResult`; the
  `control` scope; `other_used_bytes`.

## 8. Tests to write (exact)

| id | test | REQ |
|---|---|---|
| AS1 | offline: a new gated request gets 503 `NODE_OFFLINE` with `X-Seriatim-Gate: refused`, before its body is read (a body that never arrives); a request admitted before the switch finishes with 200 | 19a |
| AS2 | ungated `infer` routes, ungated `admin` routes (an admin pull through the fake) and `/seriatim/*` are served while offline | 19a |
| AS3 | barrier: an `offline` that commits while a request is between the state read and `try_acquire` (a stub gate that yields there) → that request gets `NODE_OFFLINE`, or was admitted first and finishes | 19a |
| AS4 | concurrent `offline` and `online` (50 interleavings): memory, file and `revision` agree when all have finished | 19a |
| AS5 | precedence: offline beats exposure, `NODE_STARTING` and busy, including during the startup quarantine; `online` during the quarantine or a drain shortens neither | 19a, 12a |
| AS6 | persists across restart: offline, restart, still offline with the same epoch and revision | 19a |
| AS7 | first write and replacement, each with a fault injected before the rename (open, write, fsync, replace) → 500 `INTERNAL`, file and memory unchanged, no temporary file left | 19a |
| AS8 | a fault after the rename (directory fsync; Windows: the move fails with the temporary file gone) → 500 `INTERNAL`, memory takes the new state, `ERROR` logged | 19a |
| AS9 | a kill during the write (a child process killed after the temporary file's fsync and before the rename) → restart reads the old state | 19a |
| AS10 | unreadable file (bad JSON, a wrong type, the zero epoch, an extra key) → offline, `state file unreadable`, new epoch, revision 0, `ERROR` | 19a |
| AS11 | missing file → offline, `state file missing`, new epoch; missing directory → the same | 19a |
| AS12 | Linux: the state survives an emptied tmpfs lock directory between runs | 19a, 12b |
| AS13 | `init-state`: creates an online state with a new epoch; a valid file is left unchanged (exit 0, says so); an unreadable one is never overwritten (non-zero) | 19a |
| AS14 | cancellation: a client disconnect during an `offline` call's fsync → after restart, memory and disk agree | 19a |
| AS15 | a crash between persisting and publishing → the next start reads the new state | 19a |
| AS16 | recovery: after corruption, `online` recreates the directory if needed and reports revision 1 in a new epoch; `offline` does too, staying offline | 19a |
| AS17 | idempotence: a repeated `online` writes nothing and keeps `revision`; a repeated `offline` with another reason replaces `reason` and `changed_by`, keeps `since`, increments `revision`; after a fail-closed start every call writes | 19a |
| AS18 | gated admin (`/api/create`, an unknown endpoint) → `NODE_OFFLINE`; ungated admin served | 19a, 5 |
| AS19 | slow fsync (a fake `Fs` blocking 2 s) during `offline`: ungated requests and the admission check keep answering within 100 ms | 19a |
| AS20 | an `infer` key → 403; a reason of 201 characters, empty, with a control character, a line break, U+00A0 → 400; an accepted letter, accent and symbol → 200; a body on `online` → 400 | 19a |
| AS21 | `control` scope: offline and online → 200; status → 200, redacted as `infer`; health → 200; every gated and ungated Ollama route and every `admin` route → 403 `FORBIDDEN_SCOPE` | 5, 14, #131 |
| AS22 | `keygen --scope control` prints a key the keyring accepts as `control`; `[[keys]]` with `scope = "control"` loads; an unknown scope is still refused | 14, #131 |
| AS23 | the light: green online; offline with a held slot → yellow `jobs finishing`; the slot ends → yellow `unloading models` → red with `cleared_at` once `/api/ps` reads empty | 19a, #133 |
| AS24 | unload requests: one `keep_alive: 0` per model listed, no prompt, not through the gate (a full gate does not delay it), no access line; an embedding model's 400 on `/api/generate` → retried on `/api/embed` | 19a, 7, #133 |
| AS25 | a failed unload or `/api/ps` read → yellow `unload failed: <error>`, `WARNING`, retried at the next poll, health unchanged | 19a, 18, #133 |
| AS26 | red, then a model appears in `/api/ps` → yellow and unloaded again at the re-check | 19a, #133 |
| AS27 | `online` during the unload cancels it and turns green; nothing is loaded by `online`; a stuck slot keeps the light yellow `slot stuck` | 19a, #133 |
| AS28 | a restart while offline: yellow through the quarantine, never red before `/api/ps` is read | 19a, 12a, #133 |
| AS29 | `online`'s `gpu`: per-device `other_used_bytes` from the latest sample (replayed), null where attribution is unavailable and on Apple; a device above the share → `WARNING`; no sample → `gpu: null` | 16, 19a, #134 |
| AS30 | status's capacity carries `other_used_bytes` per device, validated against the contract | 16, 17, #134 |
| P13 | PPE: offline through the sidecar with a model loaded → `NODE_OFFLINE` for a generate, a pull served, the light reaches red and `/api/ps` is empty (a generation model and an embedding model); a restart stays offline; `online` → green | 19a, #133 |

### 8.1 Quality gates

As every slice: combined and branch coverage at 80% or more, mutation at 75% or more on the
changed node modules, `td-test-ids` green, `pr-size` under its limit. Each PR quotes the CI
output in its body.

## 9. Delivery: the S4c PR series

Each PR branches from `main`; none is stacked.

| PR | what | IDs |
|---|---|---|
| S4c-0 | this TD (docs only) | none |
| S4c-1 | `state.py`, `init-state`, the state directory setting | AS6–AS13, AS15 |
| S4c-2 | `admin.py`'s switch (no unloader yet), the routes, the refusal step, status and health, the `control` scope, REQ-19a's SPEC text for these | AS1–AS5, AS14, AS16–AS22 |
| S4c-3 | the light, the unloader, `other_used_bytes`, the `online` report, their SPEC text | AS23–AS30 |
| S4c-4 | the PPE (P13), `Enforced: yes` | P13 |

## 10. Questions for the maintainer

None in this revision. Every open point is recorded in place as "Decided"; reply on the PR
to overrule any of them. The ones most worth a look:

- §2.3: a stuck slot keeps the light yellow (never red);
- §2.5: `online` reports the latest sample rather than probing again;
- §0: no `?wait_s=` long-poll; a hand-over script polls status.
