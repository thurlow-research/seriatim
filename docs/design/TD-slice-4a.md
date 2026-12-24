# TD — Slice 4a: exposure and status

**Status:** ruled; Revision 4. **Date:** 2026-12-05. The design for ADR-001 §10's S4a row. The maintainer
ruled on all 17 questions of §10 on #37 (issuecomment-7444414522), taking every
recommendation. The rulings are recorded as S4a-R1 to S4a-R17: S4a-Rn rules Qn, with its
recommendation (§10). Q18, raised by S4a-1's CI, is ruled (a) on #156 (S4a-R18).

Enforced: yes

(The `td-test-ids` check, SPEC REQ-63, reads this line. S4a's code ships as the PRs in §9.
Each PR marks the tests of the IDs its §9 row gives it with `@pytest.mark.td("<ID>")`. The
**last** one, S4a-5, set this line to `yes`, so every ID of §8 must now have a passing test:
X1 to X9 and ST1 to ST5 run in `test-linux` and `test`, P10 and P11 in the `ppe` job; IDs are
discharged from the `test-linux` and `ppe` reports only.)

**Revision 2** records those rulings and answers #148's pre-review
(issuecomment-7444376370), as review fixes, not rulings: the code block ruff formats (§2.4);
checks scheduled from their start, so a pass is never trusted longer than 300 s plus one
check's bound (§2.1, "The schedule", X4, X6); a listing that can be abandoned (§2.1, "The
check", X2); status reads Ollama through the health client (§2.3, ST5); the settings and
REQ-19's check rules move to S4a-3, which wires the monitor (§7, §9); X5's listener assertion;
and the firewall that rejects a node's own connections (§2.1).

**Revision 3** answers #148's second pre-review (pullrequestreview-6206021376), again as
review fixes: status reads Ollama through **a client of its own**, `status_client`, with two
connections, not through the health client, so status traffic can't make health report
`ollama_unreachable` (§2.3, ST5; this replaces revision 2's health-client reads); the upper
timing bounds of X2, X3 and ST5 use `TIMING_BOUND_S`, with `timer_slack()` kept for lower
bounds only; and X3's combined-bound case uses a slow listing that succeeds, so it reaches
the probes.

**Revision 4** answers the third pre-review (pullrequestreview-6206448829): `Enforced:` moves
back into the first 20 lines; ST5's reverse case asserts that health answers while status's
`/api/ps` is still stalled, so it fails if status shares health's connection; X3's slow
listing returns at `timeout_s − 2 × TIMING_BOUND_S` or earlier.

S4a-1 records the details its code fixes in §2.1 ("Fixed by S4a-1"), S4a-2 in §2.2
("Fixed by S4a-2"), S4a-3 in §2.3 ("Fixed by S4a-3"), S4a-4 in §2.6 ("Fixed by
S4a-4"), and S4a-5 in §6 ("Fixed by S4a-5"). **All five PRs of §9 are done.**

**Implements:**
- SPEC REQ-19: the fail-closed exposure check, at startup and every 5 minutes;
- SPEC REQ-17: `GET /seriatim/status`, with Ollama's `/api/ps` list and its error state, and
  the slots;
- SPEC REQ-5: the redaction of `/seriatim/status` for `infer` keys;
- SPEC REQ-18: health's two exposure reasons;
- SPEC REQ-15: a non-loopback listen address, once keys are configured and the check runs;
- SPEC REQ-16 and REQ-19a, staged only: `capacity` as `source: unavailable` and `admin_state`
  as online in the zero epoch, both valid against the contract, until S4b and S4c;
- SPEC REQ-22 and REQ-23: the new log lines and settings.

**Architecture:** ADR-001 D2 (its consequence: an Ollama upgrade can reset the bind), D3
(the refusals carry `X-Seriatim-Gate: refused`), D6 (the status scope), D7 (one new runtime
library, Q1), §6 (admission stays one synchronous step), threat rows T1 and T12.

**Not in this slice:**
- the capacity probes (REQ-16; S4b). S4a reports the staged `capacity` only;
- the durable admin switch, `NODE_OFFLINE` and health's `offline` (REQ-19a; S4c), and the
  GPU-sharing issues #131 to #135, which target S4c and S8. S4a reports the staged
  `admin_state` only, and leaves a place for `NODE_OFFLINE` ahead of the exposure codes (§3);
- node metrics, including `exposure{state}` (REQ-67; S4d);
- the deploy scripts and the local-only check (REQ-53 to REQ-58; S5, S6). The deploy order
  REQ-19 asks for (stop the sidecar before reconfiguring Ollama) is theirs;
- the gateway's use of status, health and the refusals (REQ-37, REQ-42; S7, S8);
- TLS (S11).

**Deployable after S4a.** TD-slice-1's "Exposure before S4a" kept S1 to S3 off GPU nodes,
because REQ-19 must pass before anything is admitted and REQ-15 needs it before a
non-loopback listen address. S4a removes that barrier. The first node deploy still needs the
install scripts of S5 (Windows) or S6 (macOS).

## 1. Files

| # | File | Change |
|---|---|---|
| 1 | `node/seriatim_node/exposure.py` (new) | the address list, the probe, the check, the monitor and its schedule, the test-mode fixture (§2.1) |
| 2 | `node/seriatim_node/status.py` (new) | the status document: slots, redaction, `/api/ps`, the staged `capacity` and `admin_state` (§2.2) |
| 3 | `node/seriatim_node/app.py` | the lifespan runs the first check before the listener opens and then the monitor's loop; health's exposure reasons; `new_status_client` and `GET /seriatim/status` (§2.3) |
| 4 | `node/seriatim_node/proxy.py` | the exposure refusals, right before `try_acquire` (§2.4) |
| 5 | `node/seriatim_node/gate.py` | `/seriatim/status` in `SERIATIM_ROUTES`, with the `infer` scope (§2.5); `any` (any configured key) from S4c-2a, TD-slice-4c §2.4 |
| 6 | `node/seriatim_node/config.py` | `exposure_probe_timeout_s` and `exposure_fixture` (S4a-3, which first reads them); load step 5 lifted (S4a-4) (§2.6) |
| 7 | `node/pyproject.toml` and `uv.lock` | `ifaddr`, hash-pinned (Q1) |
| 8 | `tests/node/test_exposure.py` (new) | X1 to X4, X8 |
| 9 | `tests/node/test_status.py` (new) | ST1 to ST4 |
| 10 | `tests/node/test_http_exposure.py` (new) | X5, X6 |
| 11 | `tests/node/test_http_status.py` (new) | ST5 |
| 12 | `tests/node/harness.py` | a passing monitor by default in `start_sidecar`, and a passing fixture in `process_env` (Appendix B) |
| 13 | `tests/node/test_config.py`, `test_process.py`, `test_http.py`, `test_http_auth.py`, `test_auth.py` | X7, X9; C1, C5, A4, K-OAS1 and the status route's auth rows (Appendix B) |
| 14 | `tests/behaviour/test_sidecar.py` | P10, P11; a key on every request (Q16) |
| 15 | `ppe/compose.yaml`, `tools/ppe_guard.py`, `tests/tools/test_ppe_guard.py` | the PPE with keys and a non-loopback listen address (Q16) |
| 16 | `.env.example` | the two settings (S4a-3); the listen-address rule (S4a-4) |
| 17 | `docs/SPEC.md`, `docs/adr/ADR-001-architecture.md` | §7, with the code that each change describes |
| 18 | `docs/design/TD-slice-1.md`, `TD-slice-2.md`, `TD-slice-3.md` | "Exposure before S4a" and the rows S4a changes (Appendix B) |
| 19 | `docs/design/TD-slice-4a.md` | the details fixed by the code, and `Enforced: yes` in S4a-5 |

**No contract change.** `contract/openapi.yaml` already has everything S4a serves:
`/seriatim/status` with `x-seriatim-scope: infer` (`any` from S4c-2a, TD-slice-4c §2.4) and
its redaction note, `NodeStatus`,
`Slot`, `AdminState`, `Capacity` (whose `unavailable` branch the staged report fits), health's
`ollama_exposed` and `exposure_unverified` reasons, and both codes with their flags and
`Retry-After` rules. ST4 validates every status document against it. **One new runtime
dependency** (Q1). The SPEC and ADR changes are in §7.

## 2. Modules and functions

### 2.1 `exposure.py`

#### What the check proves, and what it can't

The check connects from the node to Ollama's port (the port of `SERIATIM_NODE_OLLAMA_URL`,
11435 by default) on each of the node's own non-loopback addresses. Ollama bound to
`127.0.0.1` refuses those connections; Ollama bound to `0.0.0.0`, `::` or a LAN address
accepts at least one. So the check finds the failure D2 names: an Ollama upgrade or a
mistaken `OLLAMA_HOST` that rebinds Ollama beyond loopback.

It is a detector, not the boundary (REQ-19, "Limits of the check"):
- **A bind on another port** is not seen. A forwarder that publishes Ollama on a port of its
  own (as the PPE's `dbg-a` does on 11434, inside its namespace only) is outside the check.
  The local-only check (REQ-53) and the firewall cover it;
- **A host firewall** usually doesn't filter a node's connections to itself, so the check sees
  the bind, not what the firewall lets in. One that does is a blind spot too: a firewall
  that rejects the node's connections to its own address (a reset, read as `REFUSED`) while
  it lets the LAN reach Ollama's port makes an exposed Ollama read as `local_only`. That is
  within REQ-19's limits: the check is a detector, and the local-only check and the firewall
  rules themselves (REQ-53, SPEC §6.1) are the boundary;
- **Forwarding and NAT done elsewhere** can't be seen from the node;
- **The window:** a check starts every 300 s, and a pass is trusted for at most 300 s plus
  one check's bound after the check that gave it started (§2.1, "The schedule").

#### Types

```python
class Exposure(StrEnum):  # the contract's NodeStatus.ollama.exposure
    LOCAL_ONLY = "local_only"
    EXPOSED = "exposed"
    UNVERIFIED = "unverified"


class Outcome(StrEnum):  # one probe
    REFUSED = "refused"
    CONNECTED = "connected"
    TIMEOUT = "timeout"
    ERROR = "error"


@dataclass(frozen=True)
class Address:
    ip: IPv4Address | IPv6Address
    scope_id: int = 0  # the interface index; set for IPv6 link-local only

    def __str__(self) -> str: ...  # "192.0.2.10", or the IPv6 text with "%<scope_id>"


class ListingError(Exception): ...  # the addresses could not be listed


@dataclass(frozen=True)
class CheckResult:
    state: Exposure
    reason: str  # a fixed word: §2.1, "Combining the outcomes"
    probed: int  # how many addresses were probed
    exposed: tuple[Address, ...]  # the addresses that accepted
    failed: tuple[tuple[Address, Outcome, str], ...]  # timeouts and errors, with the errno name
    started_at: float  # the monitor's monotonic clock, when the check began
    finished_at: float
```

#### The address list

```python
def system_addresses() -> list[Address]
```
Every address of every interface, from `ifaddr.get_adapters()` (Q1), then:
1. **Loopback is dropped:** `127.0.0.0/8` and `::1`. Everything else is kept, IPv4
   link-local (`169.254/16`) and IPv6 link-local, unique-local and global addresses
   included. A wildcard bind reaches every one of them.
2. **IPv6 link-local addresses carry their scope id** (REQ-19). `ifaddr` reports an IPv6
   address as `(address, flowinfo, scope_id)`, so the id comes from the OS's own
   `sockaddr_in6`.
   - **The KAME form.** macOS's `getifaddrs` can return a link-local address with the
     interface index embedded in its second 16-bit group and `sin6_scope_id` 0. When the
     group is non-zero and the scope id is 0, the group becomes the scope id and is cleared.
     When both are set and differ, the listing is refused.
   - A link-local address left with scope id 0 can't be probed, so the listing is refused.
3. **Duplicates** (the same address and scope id on two entries) are probed once.
4. **The order** is the numeric order of `(version, ip, scope_id)`, so logs and tests are
   stable.

It raises `ListingError` when `ifaddr` raises, returns an entry it can't parse, or one of the
refusals above applies. An **empty list** after step 1 also raises it (Q6): a listing that
silently drops every address must never pass.

#### The probe

```python
def probe(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]
```
One blocking TCP connect, run in a worker thread:
- a socket of the address's family, `settimeout(timeout_s)`, then `connect()` with
  `(ip, port)` or, for IPv6, `(ip, port, 0, scope_id)`;
- **connected:** the socket is closed at once and nothing is sent. Ollama sees a connection
  open and close;
- **`ConnectionRefusedError`:** `REFUSED`;
- **`TimeoutError`:** `TIMEOUT`;
- **any other `OSError`** (`EADDRNOTAVAIL`, `ENETUNREACH`, `EHOSTUNREACH`, `EACCES`, …):
  `ERROR`, with the errno's name (Q5).

The second value is the errno's name, or `""`. **Windows refuses slowly.** Its TCP stack
retries a SYN that was answered with a reset before it reports a refusal, so a refused
connect to a node's own address takes about 2 s there, not microseconds. The probe timeout
therefore defaults to 5 s, not health's 2 s (Q4). X8 measures it on `windows-latest`.

#### The check

```python
async def run_check(
    list_addresses: Callable[[], list[Address]],
    probe: Callable[[Address, int, float], tuple[Outcome, str]],
    *, port: int, timeout_s: float, clock: Callable[[], float],
) -> CheckResult
```
1. **List,** in a thread of its own, under `anyio.fail_after(timeout_s)`. A `ListingError`,
   any other exception, or the deadline gives `UNVERIFIED`. The check doesn't wait for the
   thread, so a hung `getifaddrs` can't hang the check: it returns at the deadline and the
   abandoned thread is left to finish or not (X2). S4a-1 used an anyio worker thread with
   `abandon_on_cancel=True`; S4a-4 replaced it with a **daemon** thread (#159), because anyio's
   worker threads aren't daemon threads, so a listing that never returned would have held up
   the interpreter's exit, and each 30 s retry would have abandoned another. While an
   earlier listing still runs, the check starts no other and is `listing_failed` at once.
   The thread hands its result back with the event loop's `call_soon_threadsafe` and never
   waits for the loop to take it (#164). Three cases: the loop is still running, so the
   hand-back sets an event nobody waits for, and the next check lists again; the loop has
   **stopped but is not yet closed**, so the call is queued and dropped when the loop closes
   (anyio's `from_thread.run_sync`, used before #164, waited for it, and would have blocked
   the thread for ever); the loop has closed, so the call raises `RuntimeError` and the
   result is dropped. The sidecar runs on asyncio (uvicorn), so this is asyncio's call.
2. **Probe every address at once,** each in a worker thread with
   `abandon_on_cancel=True`, under a `CapacityLimiter(32)` of the check's own, so a node with
   many addresses never takes the threads S3's body parse uses.
3. **The probes' bound.** The probes run under `fail_after(2 × timeout_s + 1)`. A probe
   still running at the deadline counts as `TIMEOUT`. An abandoned thread ends by itself
   within its socket timeout. A refusal takes microseconds, or about 2 s on Windows, so the
   bound covers at least five rounds of 32 refusals; on a node with more addresses than
   that, the ones left over count as `TIMEOUT` and the result is `unverified`, never a pass.
   A leftover is either a probe still running or an address whose probe never got a thread;
   the second is marked `not_started` in `failed`, and S4a-R18 never discounts it.

**The check's bound** is therefore fixed: `check_bound_s = 3 × timeout_s + 1` (16 s at the
default timeout, 91 s at the largest), the listing's deadline plus the probes'. `run_check`
returns within it, whatever the OS does; the monitor's staleness rule uses it (§2.1, "The
monitor").

**Combining the outcomes,** the first rule that applies:

| rule | `state` | `reason` |
|---|---|---|
| the listing failed, or was empty (Q6) | `unverified` | `listing_failed` |
| any probe `CONNECTED` (Q7) | `exposed` | `connected` |
| any probe `TIMEOUT`, except as S4a-R18 allows | `unverified` | `probe_timeout` |
| any probe `ERROR` (Q5), except as S4a-R18 allows | `unverified` | `probe_error` |
| every probe `REFUSED` | `local_only` | `refused` |

**S4a-R18 (Q18):** a `TIMEOUT` on an IPv6 link-local address doesn't count once any other
address got a definite `REFUSED` or `CONNECTED`. It stays in `failed`, so the line lists it.
A macOS node's own `utun` link-local addresses never answer (§8.1). A timeout on any other
address, IPv4 link-local included, still counts.

**Extended by #199** (option a, ruled by the maintainer on 2026-12-10): an `ERROR` of
`ENETDOWN` (or Windows' `WSAENETDOWN`) on an IPv6 link-local address is discounted the same
way, and stays in `failed`. The interface is down (a Mac's `nan0`, which keeps its link-local
address while inactive), so nothing can reach that address; when it comes back up, the next
check probes it for real. Any other `ERROR` anywhere, and `ENETDOWN` on any other address,
still counts.

`run_check` never raises: an unexpected exception inside it is caught and gives
`unverified` with the reason `check_failed`, and an `ERROR` line with its type (never a
traceback with addresses in it).

#### The monitor

```python
class ExposureMonitor:
    def __init__(
        self,
        check: Callable[[], Awaitable[CheckResult]],
        log: RequestLog,
        *, port: int, probe_timeout_s: float,
        interval_s: float = 300, retry_s: float = 30,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    ) -> None
    async def first_check(self) -> None
    async def run(self) -> None  # the loop; returns only when cancelled
    def current(self) -> Exposure
    def refusal(self) -> Refusal | None  # synchronous; never awaits
    def health_reason(self) -> str | None  # "ollama_exposed", "exposure_unverified" or None
```

- **The state** is one `CheckResult`, or None before the first check. A check replaces it
  in **one assignment on the event loop**, after the check's last await. Admission reads it
  with `refusal()`, which never awaits, so a request sees the old result or the new one,
  never a mix (TD-slice-1 §3.2). A check in progress leaves the previous result in force.
- **`current()`:** `UNVERIFIED` before the first check; `UNVERIFIED` when the result is
  **stale**, its check having **started** more than `interval_s + check_bound_s` ago (316 s
  at the defaults); otherwise the result's state. REQ-19 checks every 5 minutes, and the
  next check starts `interval_s` after this one started and ends within `check_bound_s`, so
  a working loop always replaces a pass before it goes stale, and a stalled loop can never
  leave a pass in force longer than 300 s plus one check's bound.
- **`refusal()`:** None for `LOCAL_ONLY`; `OLLAMA_EXPOSED` for `EXPOSED`;
  `EXPOSURE_UNVERIFIED` for `UNVERIFIED`, with `retry_after` (Q8): the whole seconds until
  the next check is due, at least 1, or the probe timeout rounded up while that check is
  already running.
- **The schedule** (Q3). `first_check()` runs one check. `run()` then checks again, for
  ever, **measured from each check's start**: the next check starts at `started_at +
  interval_s` (300) after a `local_only` result, `started_at + retry_s` (30) after any other.
  `run()` sleeps until then, or not at all if the check took longer. A check's own time
  therefore never stretches the interval: checks start every 300 s, not every 300 s plus a
  check. They never overlap, since `run()` awaits each check before it computes the next
  start. A check can outlast `retry_s` (the bound reaches 91 s at the largest timeout); then
  the next one starts at once, and that only happens while the state is already not a pass.
- **The loop can't die silently.** `run_check` never raises, and `run()` also catches any
  exception around it, records an `unverified` result with the reason `check_failed`, and
  goes on. Only cancellation (shutdown) ends it. If it stopped anyway, the staleness rule
  turns the last result into `UNVERIFIED` within `interval_s + check_bound_s` of that
  check's start.

**Logging** (Q10). Each result is an `event` line (TD-slice-2 §2.4's `RequestLog.event`)
named `exposure`, with `state`, `reason`, `port`, `probed`, `exposed` (the addresses that
accepted, as text) and `failed` (each with its outcome and errno name):
- `local_only`: `INFO`, for the first result and on each change to it only, so a healthy
  node writes one line, not one every 5 minutes;
- `exposed`: `ERROR`, every check;
- `unverified`: `WARNING`, every check.

Addresses appear in this local log only. Health, status, error envelopes and metrics never
carry them (REQ-18, T12).

#### The test-mode fixture (Q14)

```python
def fixture_source(
    path: Path,
) -> tuple[Callable[[], list[Address]], Callable[[Address, int, float], tuple[Outcome, str]]]
```
`SERIATIM_NODE_EXPOSURE_FIXTURE`, accepted only with `ALLOW_UNAUTHENTICATED=true` (§2.6),
like REQ-16's probe fixture. It names a JSON file that replaces the address list and the
probes, never the monitor:

```json
{"addresses": [{"address": "192.0.2.10", "outcome": "refused"},
               {"address": "198.51.100.7", "outcome": "connected"}]}
```

Each entry is an `address`, an optional `scope_id` and an `outcome` of `refused`,
`connected`, `timeout` or `error`; `{"listing": "error"}` makes the listing fail. The file is
read at **each** check, so the next check sees an edit. An unreadable or malformed file is a
listing failure, so it fails closed. A fixture never sleeps: `timeout` is reported at once.
Since the fixture needs test mode, and test mode forces a loopback listen address (S2-R2), a
sidecar that listens beyond loopback always runs the real check.

**Fixed by S4a-1** (§1 rows 1, 7 and 8):
- **`Refusal`** is a frozen dataclass in `exposure.py`: `code` (`app.ErrorCode`), `message`
  (Appendix A's two texts) and `retry_after` (None for `OLLAMA_EXPOSED`). `exposure.py`
  imports `ErrorCode` and `RequestLog` from `app.py` at module level, as `proxy.py` does, so
  S4a-3's `app.py` imports `exposure.py` inside `create_app`, as it imports the proxy.
- **The address list.** `addresses_of(adapters)` does steps 1 to 4 on `ifaddr`'s adapters;
  `system_addresses()` calls it on `ifaddr.get_adapters()`. Also:
  - a scope id is kept for **link-local** IPv6 only: any other IPv6 address is probed with
    scope id 0, whatever the OS reports for it;
  - a KAME-form address whose embedded index **equals** its scope id is normalised too (the
    group cleared), so no link-local address in the list has a non-zero second group (X8);
  - an IPv6 text that carries a zone (`%…`), an entry that is neither a string nor an
    `(address, flowinfo, scope_id)` tuple with a non-negative integer scope id, and any
    exception while reading the adapters are listing failures;
  - only loopback is dropped, so an unspecified address, should an OS ever list one, is
    probed. A connect to it reaches loopback, so it can only make the result `exposed`, never
    a pass.
- **The probe's second value** is `""` for `REFUSED`, `CONNECTED` and `TIMEOUT`, and for an
  `ERROR` the name `errno.errorcode` gives its errno (`WSAE…` names on Windows), or `""` when
  it has none.
- **A probe that raises** (only a fake or a fixture can) counts as `ERROR`, with the
  exception's type name in place of an errno name: reason `probe_error`, unless another
  address connected (Q7).
- **`check_failed`.** `CheckResult` gains `error: str | None`, set to the exception's type
  name for `check_failed` only. Its `exposure` line is `ERROR`, not `WARNING`, and carries
  `error`, with no message and no traceback. The other unverified results keep `WARNING`.
- **The deadlines** use `anyio.move_on_after` rather than `fail_after`: the same deadlines,
  without an exception to catch. `probes_bound_s(t)` (`2t + 1`) and `check_bound_s(t)`
  (`3t + 1`) are functions of the module; `PROBE_THREADS` is 32.
- **The line's `failed`** is a list of objects, `{"address", "outcome", "errno"}`. A
  `timeout` for an address whose probe never started has `"errno": "not_started"` (§2.1
  step 3).
- **`retry_after`** is the probe timeout rounded up (at least 1) while a check is running
  **and before the first result**; after a result, the whole seconds until the next check is
  due, at least 1. So a stale result, whose next check is overdue, gives 1.
- **Staleness** applies to every state: a stale `exposed` result also reads `unverified`, as
  `current()` says, so `OLLAMA_EXPOSED` is never older than a pass may be.
- **`run()`** always awaits `sleep`, with 0 when the next check is overdue (X6's "sleep 0").
  Called without `first_check()`, it checks at once. The monitor also exposes `result` (the
  `CheckResult` in force, or None) and `stale_after_s` (`interval_s + check_bound_s`).
- **The fixture.** An entry has `address` and `outcome`, and may have `scope_id` (a
  non-negative integer); any other key, a missing one or a wrong type makes the file
  malformed. The addresses replace the listing as they are, loopback included; a repeated
  address keeps its last outcome. `error` reports an empty errno name. The probe answers from
  the last reading, and an address that reading doesn't name gets `ERROR`.
- **X8 on the development host** (Linux, with container bridges): 18 addresses, IPv4 and
  IPv6 link-local and unique-local, all refused in 0.012 s with the listener on `127.0.0.1`.
  X8 prints each runner's count and one refused probe's time; pytest shows a passing test's
  output only with `-rP` or `-s`, which the `test` job doesn't pass, so Windows' delay is on
  record when the job is re-run with either.

### 2.2 `status.py`

Pure functions, so ST1 to ST4 test them directly, beside the module's only I/O: the two Ollama
reads, `read` and `read_ollama` ("Fixed by S4a-2").

```python
ZERO_EPOCH = "0" * 32
STAGED_ADMIN_STATE: Mapping[str, object]  # until S4c-2c: {"offline": False, "reason": None,
#   "since": None, "changed_by": None, "epoch": ZERO_EPOCH, "revision": 0}
CAPACITY_NOT_BUILT = "capacity probe not built"  # until S4b-4


def staged_capacity(measured_at: str) -> dict[str, object]  # until S4b-4
def loaded_models(resp: httpx.Response | None, error: str | None) -> tuple[list[dict] | None, str | None]
async def read(client: httpx.AsyncClient, path: str, limit: int = BODY_LIMIT) -> Read
async def read_ollama(client: httpx.AsyncClient, timeout_s: float) -> tuple[Read, Read]
def slot_doc(view: SlotView, now: float, *, full: bool) -> dict[str, object]
def build_status(*, ...) -> dict[str, object]  # from S4c-2c also `admin: AdminState`
def admin_doc(state: AdminState, *, full: bool) -> dict[str, object]  # from S4c-2c
```

- **`staged_capacity`** (until S4b-4, which removes it and `CAPACITY_NOT_BUILT`: from then
  `build_status` takes the sampler's report, TD-slice-4b §2.5 and Appendix B): `source: "unavailable"`, `usable_bytes: null`,
  `basis: null`, `devices: []`, `default_num_ctx`, `kv_cache_type` and `flash_attention`
  null, `measured_at` (the request's time) and `error: "capacity probe not built"`. That is
  `Capacity`'s `unavailable` branch exactly (REQ-16: one shape for every failure).
- **`STAGED_ADMIN_STATE`** (until S4c-2c, which removes it): online, epoch 32 zeros,
  revision 0, every other field null, the shape REQ-19a gives a state just after
  `init-state`. S4c's random epochs are never the zero epoch (§7). From S4c-2c
  `build_status` takes the switch's published `AdminState` as `admin`, and `admin_doc`
  projects and redacts it (TD-slice-4c §2.4).
- **`loaded_models`** reads `GET /api/ps` (REQ-17):
  - a JSON object whose `models` is a list of objects → that list, unchanged as JSON values,
    and no error;
  - anything else → `(None, <error>)`, never an empty list. The errors are fixed strings:
    `ollama unreachable` (connect error, any timeout, the pool's included), `ollama answered
    <status>` (a status other than 200), `unreadable /api/ps response` (not UTF-8 JSON, a
    BOM, `NaN` or an infinity, a number that overflows a float such as `1e999` or a lone
    surrogate escape such as `"\ud800"` (S4a-3), nesting too deep to parse, a
    `Content-Encoding` other than `identity`, not an object, `models` missing or not a list,
    an item that isn't an object), and `/api/ps response too large` (over 1 MiB; the body is read up to that and no further).
- **`slot_doc`** gives every `Slot` property on every slot, so the shape never depends on the
  key:
  - `state`;
  - `path`, `model` and `request_id`: the holder's (TD-slice-3 §2.3), or null with no
    holder, and **null unless `full`** (REQ-5);
  - `started_at`: the holder's `started_wall` in RFC 3339 UTC with milliseconds
    (`2026-12-05T10:00:00.123Z`), or null;
  - `elapsed_s`: now minus the holder's `started_mono`, rounded to 0.1 s, or null;
  - `drain_remaining_s`: for a draining slot, rounded up to 0.1 s, otherwise null.

  A held or stuck slot has a holder; a free or draining one has none (the gate clears it).
- **`build_status`** puts the document together in the contract's order: `node`,
  `version` (`seriatim_node.__version__`), `starting` (`gate.starting()`), `admin_state`,
  `slots` (in the gate's order), `capacity`, `loaded_models` and, only with an error,
  `loaded_models_error`, then `ollama`: `reachable` and `version` from the same rule as
  health's probe (TD-slice-1 §3.4: 200, a JSON object, a non-empty string `version`), and
  `exposure` (`monitor.current()`).
- **`full`** is true for an `admin` key, and for unauthenticated test mode, where there are
  no keys and every route passes (Q11; TD-slice-2 Q12). It is false for an `infer` key, and
  from S4c-2a for a `control` key (TD-slice-4c §2.4).
  `admin_state.reason` and `changed_by` are null in the staged state anyway; S4c redacts
  them for `infer` and `control` keys through the same flag.

**Fixed by S4a-2** (§1 rows 2 and 9):
- **The reads live in `status.py`,** so S4a-3's handler stays short and `app.py`, the
  slowest module to mutate, gains no read logic. They are the module's only I/O:
  - `read(client, path)` is one streamed `GET`. A 200's body is read up to `BODY_LIMIT`
    (1 MiB) and stops at the chunk that crosses it, so at most one chunk past the limit is
    read; exactly 1 MiB is accepted. Any other status is returned with no body read.
    `httpx.TransportError` (every httpx timeout, a connect error, a broken or truncated
    response) is `ollama unreachable`. The request sends `Accept-Encoding: identity`, and a
    200 with any other `Content-Encoding` is `unreadable {path} response` with its body
    unread: httpx decodes a whole network chunk before the cap is checked, and one 64 KiB
    gzip chunk can decode to 64 MiB, so a compressed body would make the cap a bound per
    raw chunk, not per byte (#157 review);
  - `read_ollama(client, timeout_s)` runs both reads in one task group under **one**
    `move_on_after(timeout_s)`, so both deadlines start at the same instant (Q13). A read
    still running at the deadline is `ollama unreachable`; the other keeps its result.
    S4a-3 calls it with `status_client` and `health_probe_timeout_s`.
- **`/api/version` and `/api/ps` share the 1 MiB limit.** An oversized `/api/version`
  reads as not reachable, like any other response that fails health's rule.
- **`ollama_version(version_read)`** applies health's rule (200, a JSON object, a non-empty
  string `version`) and gives the version or None; `reachable` is "not None", so `200 {}` is
  `reachable: false`. It repeats `app._probe`'s rule, which this PR doesn't touch; S4a-3 may
  make the probe use it.
- **`loaded_models(resp, error)`** returns `(None, error)` when `resp` is None (and
  `ollama unreachable` if no error was given, so `loaded_models: null` never comes without
  `loaded_models_error`). A JSON `null` body, an empty body and `{"models": null}` are
  `unreadable /api/ps response`.
- **The JSON is parsed as strictly as `num_ctx.parse_body`'s:** UTF-8 only (a BOM and
  UTF-16 are unreadable), `NaN` and the infinities refused, and nesting too deep to parse
  (`RecursionError`) is unreadable, not an exception. Python's `json.loads` accepts `NaN`,
  and the route's `JSONResponse` (`allow_nan=False`) would then fail with a 500 where §2.3
  requires a 200 with `loaded_models: null` (#157 review). S4a-3 found two more
  values `json.loads` accepts and `JSONResponse` can't serialize: numbers that overflow a
  float (`1e999` reads as an infinity, without calling `parse_constant`) and a lone
  surrogate escape (`"\ud800"` reads as a string UTF-8 can't encode) (#158 review and
  pre-review). So the rule is the serialization itself: `_json` parses, then runs
  `json.dumps(doc, ensure_ascii=False, allow_nan=False).encode("utf-8")`, `JSONResponse`'s
  own options, and a body that fails is unreadable. That covers `NaN` and the infinities too,
  so no `parse_constant` or `parse_float` hook is needed. Integers of any size, and surrogate
  pairs, are kept.
- **`full_view(principal)`** gives `full`: True for None (test mode) and for an `admin`
  principal, False for `infer` (and, from S4c-2a, `control`).
- **`slot_doc(view, now, *, full)`** takes no `wall`: `started_at` comes from the holder's
  `started_wall`. `build_status` is keyword-only and pure: `node`, `starting` and `slots`
  (read from the gate first), `now` (the gate's monotonic clock, read after the slots, so
  `elapsed_s` is never negative), `wall` (the request's time, for `capacity.measured_at`),
  the two reads, `exposure` (`monitor.current()`) and `full`. Until S4c-2c, `admin_state`
  is a fresh copy of `STAGED_ADMIN_STATE`, a read-only mapping. From S4c-2c `build_status`
  also requires `admin`, the switch's published `AdminState`, and `admin_state` is
  `admin_doc(admin, full=full)`: a fresh dict, with `reason` and `changed_by` null unless
  `full` (TD-slice-4c §2.4).
- **Rounding.** `elapsed_s` is `round(…, 1)`. `drain_remaining_s` is rounded up to 0.1 s with
  a 1e-9 allowance, so a float such as 0.1 + 0.2 shows as 0.3, not 0.4. Times are RFC 3339
  UTC with milliseconds, rounded to the nearest millisecond (the log's `ts` truncates).

### 2.3 `app.py`

- **`create_app(…, exposure: ExposureMonitor | None = None)`.** Tests inject a monitor;
  otherwise the lifespan builds the real one: `run_check` over `system_addresses` and
  `probe`, or over the fixture when `exposure_fixture` is set, with
  `exposure_probe_timeout_s`.
- **The lifespan** (Q2):
  1. the gate is built, and its startup quarantine starts (REQ-12a), as today;
  2. `await monitor.first_check()`, **before `yield`**. uvicorn opens its listener only
     after the lifespan's startup completes, so no request of any kind reaches the sidecar
     until the first check has a result. The wait is bounded by the check's bound (§2.1),
     about one probe timeout on a typical node;
  3. `tasks.start_soon(monitor.run)`, beside test mode's warning task; shutdown cancels it.

  Whatever the first result is, the lifespan then yields, so an exposed or unverified node
  still serves health, status and ungated routes, and says why gated requests are refused.
- **Health** gains `monitor.health_reason()` after `starting`, so the reasons keep REQ-18's
  order: `ollama_unreachable` or `ollama_bad_response`, `slot_overdue`, `slot_stuck`,
  `starting`, then `ollama_exposed` or `exposure_unverified` (and, from S4c,
  `offline_admin`).
- **`GET /seriatim/status`** is a Starlette route beside health. Its handler:
  - reads `GET /api/version` and `GET /api/ps` from Ollama at the same time, through
    **`status_client`**, with `read_ollama(status_client, health_probe_timeout_s)`: both
    under one `move_on_after` deadline started at the same instant (Q13; "Fixed by S4a-2",
    §2.2). A read that can't finish in time, the wait for a connection included, is
    `ollama unreachable`, reported as `reachable: false` or `loaded_models_error` like any
    other (ST5);
  - reads the principal the dispatcher left in the scope (`PRINCIPAL_KEY`, TD-slice-2 §2.4)
    for `full` (§2.2);
  - answers 200 with `build_status(...)`, `X-Seriatim-Gate: ungated`, `X-Seriatim-Node` and
    `X-Request-Id`. Once authorised, status never answers an error of its own: an Ollama
    failure is in the document (`reachable: false`, `loaded_models: null`).
- **`new_status_client(settings)`**, beside `new_health_client` and of the same shape (every
  phase bounded by `health_probe_timeout_s`), with **two** connections, one for each of
  status's reads. The lifespan opens it with the health client and closes it in the same
  `finally`. Status uses no other client, for two reasons:
  - **not the shared ungated client:** proxied ungated traffic (a long `/api/pull`, many
    `/api/tags`) can hold every connection of that pool, and status would then wait on it;
  - **not the health client:** it has one connection, and health's probe counts the wait for
    it inside its `fail_after` and maps any timeout to `ollama_unreachable`. Status reads on
    it would let a slow `/api/ps` or a burst of status polls make health answer 503 while
    `/api/version` itself answers at once, against REQ-18's definition, and status's own
    two reads would serialise.

  So neither proxied traffic nor health can delay status, and status can't delay health. A
  burst of status polls can only make status's own reads wait, within their deadline; that
  shows as `reachable: false` in status, never in health.
- **`_health_route` becomes `_seriatim_route(handler, …)`**, shared by both routes: the same
  one line once the response is sent, the same handling of a failed write. Health keeps
  `scope: none`, `client: null` and `DEBUG`. Status logs `scope: infer` (`any` from S4c-2a, TD-slice-4c
  §2.4), the key's `client`,
  `model: null`, `outcome: ok`, at `DEBUG` for a 200 and `ERROR` for an internal error (Q12).

**Fixed by S4a-3** (§1 rows 3 to 6, 12, 13, 16 and 17; §2.3 to §2.6):
- **The monitor the lifespan builds** comes from `_Dispatcher._new_monitor`: `run_check` over
  `exposure.system_addresses` and `exposure.probe`, or over `fixture_source(exposure_fixture)`,
  at Ollama's port and `exposure_probe_timeout_s`, on `time.monotonic`, with the default
  300 s and 30 s. `exposure.py` and `status.py` are imported inside the methods that use them.
- **The lifespan's order:** the gate, the clients (health's and `status_client`), the proxy,
  then, in the task group, test mode's warning task, `await monitor.first_check()`,
  `start_soon(monitor.run)`, `yield`. The warning task starts before the first check, so test
  mode is announced while the check runs; nothing is served until it ends.
- **`Proxy`'s monitor is optional,** as its limits are: the app always passes its own, and
  None, for a proxy a test builds alone (`test_streaming.py`, `test_http.py`), has no
  exposure step. The refusal records `wait_ms` from the request's arrival, as the 429 does.
- **Status's `full` fails closed.** The handler reads the principal the dispatcher left; a
  None gives the full view only when there is no keyring (test mode). With keys, a missing
  principal is redacted, so a later change that forgets to set it can't show holders to an
  `infer` caller (pre-review hardening).
- **`gate.SERIATIM_ROUTES`** maps each path to a `SeriatimPath(methods, scope)`; the 405's
  `Allow` reads its `methods`. **`Gate.now()`** gives the gate's monotonic clock, for
  `build_status`'s `now`.
- **`_seriatim_route(scope, receive, send, where)`** takes the dispatcher's route fields, so
  health's line is unchanged and status's has `scope: infer` (`any` from S4c-2a) and the
  key's `client` (null in
  test mode). Both handlers leave their status under one scope key, and share one outcome
  table (200 `ok`, 503 `degraded`; anything else is `internal_error`, at `ERROR`).
- **The handler** reads Ollama first, then `gate.starting()`, `gate.slots()` and `gate.now()`,
  then the wall clock for `capacity.measured_at`, so the slots are as fresh as the reads.
  Health's `_probe` keeps its own rule: `status.ollama_version` is not reused, so `app.py`
  changes no more than the wiring needs. The two agree on a body's status code and on the
  `version` field, but not on what is readable JSON: health's `json.loads(bytes)` accepts a
  BOM, UTF-16 and UTF-32, `NaN`, the infinities, `1e999` and lone surrogates anywhere in the
  document, where
  status's strict parse (§2.2) refuses them. So a `/api/version` body carrying one of those
  next to a good `version` is `ok` to health and `reachable: false` to status. Real Ollama
  sends none of them; status must refuse them, since it serializes what it reads, and health
  serializes nothing it reads. Health's probe is S1's, and is not changed here (#158 review).
- **`create_app` refuses the exposure fixture outside test mode** (`ConfigError`, the same
  message `load_settings` gives), as it refuses no keys: `Settings` built directly never
  passes `load_settings`, and a fixture would let a file stand in for the real check (Q14;
  #158 review). `_new_monitor` is reached only through `create_app`'s app.
- **The harness** (Appendix B): `start_sidecar(…, exposure=…)` takes a factory of the
  settings, `passing_monitor` by default, a real monitor over `run_check` with
  `PASSING_ADDRESSES` (192.0.2.10 and 192.0.2.11), both refusing; `monitor_for` builds one
  over any listing and probe. `start_process` writes the refusing fixture into the log
  directory (`fixture_file`), not the lock directory, which R4 makes unusable, and
  `process_env` names it. Each process gets its own fixture file, written once before its
  spawn, so no child reads a file a later spawn is rewriting (R6 starts four).
  `ThreadServer.start` waits `START_S`: 10 s plus `check_bound_s` at the default probe
  timeout (16 s), so a sidecar that runs the real first check starts whatever the host's
  interfaces. `ThreadServer.call` runs a coroutine on the server's own loop, where X9 runs
  its extra checks, as the monitor's one-loop contract requires. `collect_status_bodies` adds every status document to
  `contract_bodies`, which validates it against `NodeStatus`, formats included.
- **The files** (§9). S4a-3 is 15 files with X9's process case kept: the four modules,
  `status.py` (the values status can't serialize), `.env.example`, the harness, six test files
  (`test_http_exposure.py`, `test_http_status.py`, `test_config.py`, `test_process.py`,
  `test_http.py`, `test_auth.py`), `SPEC.md` and this TD. `TD-slice-2.md`'s four table
  lines (Appendix B's §3 step 9 and §4 row) move to S4a-4, which changes the earlier TDs
  anyway, to make room for `status.py` (#158 review). `test_http_auth.py` is not changed:
  ST5's auth rows are in `test_http_status.py`, and its A12 and A13 sidecars, built with
  `create_app` and serving ungated routes only, run the real check (on a macOS runner its
  `utun` link-local timeouts make each start wait about one probe timeout), which
  `START_S` covers. `test_exposure.py` is not changed either: X6 and X9 are tested through the
  app, and its unmarked monitor and fixture tests stay as they are.
- **X6** drives the lifespan by hand with a scripted check, an injected clock and sleep;
  recovery and `Retry-After` are tested over sockets, with a sleep the test releases.
  **X9**'s process case runs in `test_process.py`, and R1 carries X9 too: with every address
  refusing, R1 holds.
- **ST5** also asserts that `started_at` is rounded to the millisecond, not truncated
  (x.1236 s shows `.124`), and that the status line is `ERROR` with a 500 when the handler
  fails.

### 2.4 `proxy.py`

- **`Proxy` takes the monitor** as an argument, like the limits (TD-slice-3 §2.4).
- **The refusal step.** In `__call__`, for a gated route, right before
  `self.gate.try_acquire(...)` and with **no await between them**:

  ```python
  refusal = self.exposure.refusal()
  if refusal is not None:  # the body is never read (B3)
      await self._refuse(
          send,
          where,
          outcome,
          "exposure",
          refusal.code,
          refusal.message,
          close=outcome.body_pending,
          retry_after=refusal.retry_after,
      )
      return
  r = self.gate.try_acquire(where["path"], rid)
  ```

  So the exposure codes come before `NODE_STARTING` and busy (REQ-19a's precedence), and
  S4c puts `NODE_OFFLINE` in front of them in the same synchronous run.
- **What the refusal is:** no slot is taken, the body is never read (`Connection: close`
  when one is pending, as for the 429), and Ollama is not contacted. `ErrorFactory` already
  forces `X-Seriatim-Gate: refused` for both codes (`_FIXED_GATE`), and sends `Retry-After`
  only when `retry_after` is given, so `OLLAMA_EXPOSED` has none, as the contract says.
- **The line** has `outcome: exposure` for both codes (Q9), at `INFO`, `slot_end: none`,
  `wait_ms` set and `hold_ms` null, like the 429's.
- Ungated routes, `/seriatim/*` and the 413 on `Content-Length` (which comes first, before
  admission) are unchanged.

### 2.5 `gate.py`

- `SERIATIM_ROUTES` maps each path to its methods **and its scope**:
  `/seriatim/health` → `GET`, `none`; `/seriatim/status` → `GET`, `infer`. From S4c-2a
  (TD-slice-4c §2.4, #131) status's scope is `any`, so a `control` key reads it too.
- `classify` returns that scope for a known pair. A wrong method or an unknown
  `/seriatim/*` path keeps the `admin` scope (S2-R3). So `GET /seriatim/status` needs any
  key, and `POST /seriatim/status` gets 401, 403 with an `infer` key, and 405 with an
  `admin` key (TD-slice-2 §4).
- `auth._HEALTH` is unchanged: only `GET /seriatim/health` skips reading credentials.

### 2.6 `config.py`

The two settings come in S4a-3, the PR that reads them (§9); S4a-1's module takes the
timeout and the fixture path as arguments and reads no setting.

- **`exposure_probe_timeout_s`:** a float, `0 < t ≤ 30`, default 5 (Q4).
- **`exposure_fixture`:** a path, default unset. Load step 6 refuses it, exit 2 naming
  `SERIATIM_NODE_EXPOSURE_FIXTURE`, unless `ALLOW_UNAUTHENTICATED=true`, as it refuses
  another lock directory (Q14).
- **Load step 5, lifted in S4a-4** (REQ-15; Q15). The listen address:
  - must be an IP literal, IPv4 or IPv6, without a zone (`%…`). A host name is refused, as
    today;
  - must be loopback, a wildcard, a unicast IPv4 address, or a global-unicast or
    unique-local IPv6 address (the ruling on #164; "Fixed after S4a-4" below lists what is
    refused);
  - **loopback** (`127.0.0.0/8`, `::1`) is always accepted;
  - **anything else**, the wildcards `0.0.0.0` and `::` included, is accepted only when keys
    are configured and `ALLOW_UNAUTHENTICATED` is not set. With the flag set it is refused
    whatever the keys (S2-R2). The exposure check has no off switch, so "the exposure check
    is active" (REQ-15) holds in every sidecar from S4a-3 on;
  - `listen_port` must differ from the upstream's port, so the check can never mistake the
    sidecar for Ollama.

  Each refusal exits 2 naming `SERIATIM_NODE_LISTEN_HOST` (or `_LISTEN_PORT`). The message
  for a non-loopback address names what is missing: keys, or the flag that must be unset.
- **`::`** listens on IPv6 only, on every platform: uvicorn binds through asyncio's
  `create_server`, which sets `IPV6_V6ONLY` on every IPv6 socket. `.env.example` says so; an
  operator who wants IPv4 clients sets `0.0.0.0` or a specific address.

**Fixed by S4a-4** (§1 rows 1, 6, 8, 13, 16 to 18; §2.1, §2.6):
- **The messages.** A host that isn't an IP literal without a zone (a name, `""`, a zone
  such as `::%eth0`, or a form `ipaddress` refuses, like `127.1`):
  `SERIATIM_NODE_LISTEN_HOST: '<host>' is not an IP literal without a zone`, in every mode. A
  non-loopback literal refused: `SERIATIM_NODE_LISTEN_HOST: '<host>' is not a loopback
  address, so it needs <missing>`, where `<missing>` is `keys ([[keys]] in the
  SERIATIM_NODE_CONFIG file)`, `SERIATIM_NODE_ALLOW_UNAUTHENTICATED unset`, or both joined
  by "and". The port: `SERIATIM_NODE_LISTEN_PORT: <port> is the port of
  SERIATIM_NODE_OLLAMA_URL; listen on another`, in every mode.
- **Order.** Load step 5 runs before the keys' step 7, so with no keys and no flag a
  non-loopback address is refused naming `SERIATIM_NODE_LISTEN_HOST` (and the missing keys),
  and a loopback one by step 7's `SERIATIM_NODE_KEYS` refusal. The literal check comes first,
  then the loopback rule, then the port.
- **`::ffff:127.0.0.1`** (IPv4-mapped) is not loopback to the rule, as before: it needs keys
  and no flag, like any other non-loopback literal. (Superseded by #164: every IPv4-mapped
  address is now refused, below.)
- **`create_app` doesn't check the listen address:** it never binds one. `main()` passes
  `listen_host` and `listen_port` to uvicorn as loaded.
- **The tests.** X7's load cases are in `test_config.py`, beside C5 and C11, which now carry
  the rule as lifted; its `main()` cases are in `test_auth.py`, beside A4, whose
  "always refused" case became X7's refusals with what is missing.
- **#159 (§2.1, step 1).** The listing runs in a daemon thread and hands its result back
  through an `anyio.Event`, set from the thread; a thread that ends after its loop has
  closed drops the result. (#164 made the hand-back one that never waits: §2.1, step 1.)
  The probes keep anyio's worker threads: each ends within its socket timeout, so none can
  hold up the exit for long. X2 gains the case.
- **Carried over from S4a-3.** TD-slice-2's §3 step 9 and §4 status row (Appendix B), and
  N10's `began < asked < ended` assertion dropped: the spy's gate makes it hold by
  construction.

**Fixed after S4a-4 (#164)** (§2.1, §2.6; X2, X7):
- **The listen host's form.** The maintainer's ruling on #164
  ([issuecomment-7472767378](https://github.com/thurlow-research/seriatim/issues/164#issuecomment-7472767378)):
  "the listen host is loopback, a wildcard (0.0.0.0 or ::), or a specific global-unicast or
  ULA ([the `fc00`/7 prefix]) IPv6 address, or a unicast IPv4 address. Refuse link-local, multicast and
  IPv4-mapped at load step 5 with exit 2. Keys stay required for anything that isn't
  loopback; trust rests on keys, not the network." Load step 5 checks the form after the
  literal check and before the loopback rule, in every mode, so keys and the flag never
  change the answer. Refused:
  - IPv4: multicast (`224/4`), the broadcast address (all ones), the rest of the reserved
    `240/4` block, link-local (`169.254/16`), and "this network" (`0/8`) other than the
    wildcard `0.0.0.0`. "Unicast" is read as the assignable unicast space: `240/4` is
    reserved and `0/8` means "this network", so neither is a unicast address a node should
    be reached at. Linux will still bind an address in either if one is configured, so this
    refusal is a policy, not a guard against a failing bind;
  - IPv6: IPv4-mapped (`::ffff:0:0`/96, written out in the message, since Python
    versions print this prefix differently), link-local (`fe80`/10), multicast (`ff00`/8), and
    anything else outside the global-unicast `2000`/3 and unique-local `fc00`/7 prefixes,
    `::` and `::1` apart (the old site-local `fec0`/10 and the discard-only `100`/64
    included). The check compares `::` and `::1` by value: newer Pythons answer
    `is_loopback` for an IPv4-mapped address from the address it maps.

  The message names the variable, the form and its prefix, then what is allowed:
  `SERIATIM_NODE_LISTEN_HOST: '<host>' is <form> (<prefix>); listen on loopback, a wildcard
  (0.0.0.0 or ::) or a unicast address`, where `<form>` is `a multicast address`, `a
  link-local address`, `an IPv4-mapped address`, `a reserved address`, `a 'this network'
  address`, or `neither global unicast (<prefix>) nor unique local (<prefix>)` (with no
  prefix after it), and the broadcast address is `the broadcast address` (no prefix).
  **IPv4-mapped addresses were accepted as non-loopback (with keys and no flag) before
  #164; they are now refused.** The order is now: the literal check, the form, the
  loopback rule, the port.
- **The listing's hand-back (§2.1, step 1)** never waits for the loop, so a listing that
  ends after its loop has stopped but before it is closed no longer blocks its thread for
  ever; the loop and the event are taken before the listing is marked as running.
- **Tests.** X2 gains the stopped-loop case and the recovery path, and waits on a
  `started` event rather than assuming the thread ran within the first check. X7 gains
  the refused forms in every mode, with their boundaries, and `main()` cases for the port
  (the upstream's default port, and both ports from the file) and for a refused form.

## 3. Request flow

TD-slice-2 §3's table, with S4a's changes in bold. The first rule that applies answers:

| step | check | answer | since |
|---|---|---|---|
| 1–4 | HTTP version, framing, raw path present, path safety | 505, 400, 500, 400 | S1 |
| 5 | `classify()` | — | S1 |
| 6 | auth | 400, 401, 401, 403 | S2 |
| 7 | `/seriatim/*`: unknown path, wrong method, health, **status** | 404, 405, health, **status** | S1, **S4a** |
| 8 | `Content-Length` over the limit (buffered routes) | 413 | S1 |
| 9 | gated: `NODE_OFFLINE` (S4c), then **`OLLAMA_EXPOSED` or `EXPOSURE_UNVERIFIED`**, then `NODE_STARTING`, then busy | 503 or 429 | S1, **S4a**, S4c |
| 10 | the body, the exchange with Ollama | as TD-slice-1 §5 | S1 |

**At startup,** in order: the settings, the singleton lock, `create_app`, then the lifespan:
the gate (quarantine starts), **the first exposure check**, **the listener opens**, **the
monitor's loop starts**. The quarantine and the first check overlap, so on a typical node the
check adds nothing to the time before admission: `drain_s` (10 s by default) is longer than
the check.

Consequences:
- **An exposed or unverified node never admits a gated request,** whatever its slots say. An
  exposed node in its quarantine answers `OLLAMA_EXPOSED`, not `NODE_STARTING`, so the
  gateway learns the cause that isn't retryable (REQ-19a's precedence).
- **Ungated requests are still served,** `POST /api/pull` included, and so are health and
  status, so an operator can see the state and fix the node through the sidecar (REQ-19 limits
  the refusal to gated requests; SPEC §5).
- **Auth still comes first.** An unauthenticated client never learns that the node is
  exposed (T11); health, which needs no key, says only `ollama_exposed`.

## 4. Error mapping

| Condition | Reply | `Retry-After` | `X-Seriatim-Gate` | log `outcome` | slot |
|---|---|---|---|---|---|
| The monitor's state is `exposed` | 503 `OLLAMA_EXPOSED`, `error`: "Ollama is reachable from the network on this node" | none | `refused` | `exposure` | none taken |
| The state is `unverified`: before the first result, a listing failure, an empty list, a probe timeout or error, a failed check, or a stale result | 503 `EXPOSURE_UNVERIFIED`, `error`: "the node has not verified that Ollama is unreachable from the network" | the seconds to the next check (Q8) | `refused` | `exposure` | none taken |

Both are `replay_safe: true`; `OLLAMA_EXPOSED` is `retryable: false` and
`EXPOSURE_UNVERIFIED` `retryable: true` (the contract's table). The messages are fixed text,
never an address. Health's reasons:

| monitor state | health (switch online) | `reasons` adds |
|---|---|---|
| `local_only` | unchanged | nothing |
| `exposed` | 503 `degraded` | `ollama_exposed` |
| `unverified` | 503 `degraded` | `exposure_unverified` |

The `degraded` column is S4a's result, and from S4c it holds while the admin switch is
online. With the switch offline (S4c, REQ-19a), health is 503 `status: offline` whatever
the monitor's state, and `offline_admin` comes last in `reasons`, after the exposure
reason, as REQ-18 orders them (TD-slice-4c §2.3; #237 F14). X5's health results are
with the switch online.

## 5. Behaviour fixed in this TD

- **The check sends nothing to Ollama.** A probe opens a TCP connection and closes it. It
  never sends a request, so it can't load a model or appear in Ollama's request log.
- **Exposed wins over uncertain** (Q7): one accepting address makes the node exposed, even if
  another timed out.
- **An uncertain check never counts as a pass** (REQ-19): a listing failure, an empty list,
  a timeout, any other connect error, a check that raised and a stale result are all
  `unverified`. The one exception is S4a-R18: a probe of an IPv6 link-local address that ran
  and timed out, or failed with `ENETDOWN` (#199), doesn't count once another address
  answered definitely (§2.1). An address
  that was never probed always counts.
- **Recovery is automatic.** The next check that passes lifts the refusal; no restart is
  needed. After a failed check it comes within 30 s (Q3).
- **Status is served whatever the state:** during the quarantine, while exposed, and with
  Ollama down (`reachable: false`, `loaded_models: null`, and `exposure` as the monitor says).
- **The status document's shape never depends on the key.** Redacted fields are present, as
  null (REQ-5).
- **Admission stays one synchronous step** (ADR-001 §6). The exposure refusal, the
  quarantine and the slots are read with no await between them.

## 6. Configuration

| key | rule |
|---|---|
| `exposure_probe_timeout_s` | float, `0 < t ≤ 30`, default 5 (Q4) |
| `exposure_fixture` | a path, test mode only (`ALLOW_UNAUTHENTICATED=true`); otherwise exit 2 (Q14) |
| `listen_host` | an IP literal without a zone, in a form §2.6 allows (loopback, a wildcard, a unicast IPv4 address, or a global-unicast or unique-local IPv6 address; #164); non-loopback only with keys and without `ALLOW_UNAUTHENTICATED` (S4a-4; Q15) |
| `listen_port` | 1 to 65535, and not the upstream's port (S4a-4) |

The interval (300 s) and the retry interval (30 s) are not settings: REQ-19 fixes the first,
and the second only shortens the time to recovery (Q3). Tests change both through
`create_app(exposure=…)`, never through the environment.

**The PPE (Q16).** S4a-5 runs `node-a` as a node runs, not in test mode:
- `ppe/ppe up` generates an `infer` key and an `admin` key with `seriatim-node keygen`'s
  format, writes them to `ppe/data/keys.json` (mode 0600, gitignored, never committed), and
  writes `node-a`'s config file, `ppe/node.toml`'s limits plus the two `[[keys]]` tables, to
  `ppe/data/config/node.toml`, which `compose.yaml` binds read-only;
- `node-a` drops `ALLOW_UNAUTHENTICATED`, keeps `SERIATIM_NODE_LOCK_DIR=/run/seriatim` (the
  Linux default, so it is allowed outside test mode), and listens on `0.0.0.0:11436` inside
  `ollama-a`'s namespace, which publishes it on the host's `127.0.0.1:11436` as today. `fwd-a`
  goes, which frees its 0.1 CPU;
- the P tests read the keys from `ppe/data/keys.json` and send the `infer` key, or the
  `admin` key on the admin routes (P4's pull and delete) and on the gate probe, which is an
  unknown gated pair and so needs `admin` (REQ-5).

So the PPE runs a non-loopback listen address with keys and the real exposure check, with
Ollama on `127.0.0.1:11435` beside it: the layout of a GPU node.

**Fixed by S4a-5** (§1 rows 14, 15 and 17 to 19):
- **The files `ppe/ppe up` writes** (`tools/ppe_guard.py`'s `write_keys`), as its last step
  before `compose up` (from #284, before `compose create`: see the note on the order
  below): after the guard has passed and the checked file's hash has been checked
  again, so an `up` refused by either leaves a running PPE's keys and `keys.json` as they
  were. Until then, if `ppe/data/config/node.toml` is missing or a symlink, a key-less copy of
  `ppe/node.toml` stands in, so the bind source exists when the guard resolves it. If either
  path exists as anything but a regular file or a symlink (a directory, which Docker makes at
  a missing bind source), `up` refuses, naming it, before it writes anything:
  - `ppe/data/keys.json`, mode 0600: `{"infer": <key>, "admin": <key>}`. Each key is
    `seriatim_` and 43 base64url characters, `keygen`'s format; the guard is standard library
    only, so it makes them itself rather than running `seriatim-node keygen`;
  - `ppe/data/config/node.toml`: `ppe/node.toml` as it is, then one `[[keys]]` table per key,
    with the ids `ppe-infer` and `ppe-admin`, the scope and the SHA-256 digest, as `keygen`
    prints them. The key itself is never in it. It is mode **0644**, not 0600: `node-a` runs
    as root with every capability dropped, so without `CAP_DAC_OVERRIDE` it can read only
    what any user can, and the file is owned by whoever ran `up`.
  - Each file is written to a new temporary file in its directory and renamed over the old,
    so a symlink left in its place is replaced, never followed, and a failed write removes
    its temporary file and leaves the file it was to replace as it was. `node.toml` is
    written before `keys.json`: if `keys.json`'s write then fails, a running `node-a` still
    has the old keys (it reads them only when it starts) and `keys.json` still holds them, so
    the tests' keys work until `node-a` next starts. `ppe/data/config` joins the data
    directories the guard refuses as symlinks (SPEC §8.3).
- **New keys on every `up`,** and `compose up` gains `--force-recreate`: a running `node-a`
  read its keys when it started, so without the recreate a second `up` would leave it on the
  old keys while the tests read the new ones. What can still happen: a `compose up` that
  fails part-way can leave the new keys in both files while an old `node-a` runs on the old
  ones; the next successful `up` repairs it, with new keys and recreated containers. `compose
  up` also gains `--remove-orphans`, so an older PPE's `fwd-a` is removed. `purge` deletes
  the keys with `ppe/data/`; `down` leaves them, unused and gitignored.
  - **The order from #284** (S4c-1; SPEC §8.3). `up` no longer runs `compose up`. After the
    key write, `compose create --force-recreate --remove-orphans` recreates the containers,
    none started, so `node-a` still reads the keys just written when it starts and `fwd-a`
    is still removed. The first-init step then runs in a one-off container with `node-a`'s
    mounts. Last, `compose start --wait` starts the other services (with none, no `compose
    start` runs, as one naming none would start node-a too) and `docker start`
    starts `node-a`'s container by the id `up` checked, and `up` waits for it to run (and be
    healthy, if its image has a health check) within the readiness wait (`READY_TIMEOUT`,
    120 s); a ready state from an inspect that returns after the wait is late, and fails as
    one never ready does, and so does an Ollama version received after its own wait (#298).
    Each inspect's subprocess deadline is the wait's end plus 30 s, enforced once its launch
    returns (a launch that itself stalls is not cut short, so the first kill can come after
    the deadline), with up to 30 s more to reap a killed one, so a stalled inspect can delay
    the report past both.
    `node-a` may depend on another service only
    with `service_started`, the one condition `compose start --wait` keeps for a service it
    does not start (#284 F15, F16). `up` needs a Compose whose `docker compose start --help`
    lists `--wait` (v2.40.3's does not); one without it is refused first, before the keys or
    any container change (#284 F17). What a failure leaves
    (#284 F12):
    - a `compose create` that fails part-way: an old `node-a` may still run on the old keys,
      as above;
    - a state volume `up` does not own, or a label it never writes, read just after the
      create: `node-a`'s container removed, the volume left as it is, and nothing started;
    - a failed `compose ps` of `node-a`, label read or first-init step: every container
      recreated and stopped;
    - a failure in `compose start`: `node-a` recreated and stopped, with any other service
      `compose start` had started running;
    - the checked `node-a` container gone before its start: no `node-a` container from this
      `up`, the other services running; a replacement made meanwhile by anything else is not
      started by `up`, and is left in whatever state it was made (#284 F18);
    - a `docker start` that Docker refuses for the checked container still there (say,
      `ollama-a`, whose network namespace `node-a` joins, exited meanwhile): `node-a`
      recreated and not started, the other services as `compose start` left them;
    - a `node-a` that starts and then exits, dies, pauses or turns unhealthy, or is not
      ready in time, or whose inspect stalls: `node-a` in that state (an exited or dead one stopped), the other
      services running;
    - Ollama not answering, or a failed model pull: every container running, `node-a`
      ready on the new keys.

    In each case the next successful `up` repairs it.
- **compose.yaml.** `node-a` sets `SERIATIM_NODE_LISTEN_HOST: 0.0.0.0` and `LISTEN_PORT:
  "11436"`, drops `ALLOW_UNAUTHENTICATED`, and mounts `./data/config/node.toml` read-only
  where it mounted `./node.toml`. `fwd-a` is gone, and its 0.1 CPU and 64 MiB are left free,
  not given to another service: 3.9 CPUs and 5,888 MiB in all. `ollama-a` still publishes
  `127.0.0.1:11436`, now `node-a` itself.
- **The keys in the tests** come from `SERIATIM_PPE_KEYS` (default `ppe/data/keys.json`),
  read when a test first needs them, so the `test` job, which collects the file without a
  PPE, never looks for it. P5 sends the `infer` key to the sidecar only, never to plain
  Ollama. P4's held request writes `Authorization` in its raw head.
- **P10's comparison.** The held-slot views are read with both keys during one stream of
  P10's own. The comparison with Ollama comes after that stream, once `wait_free` shows the
  slot free, so the stream's model is loaded and every slot is `free`. `/api/ps` lists models
  in no fixed order (a Go map, as P5 found), so both lists are compared sorted by name; each
  entry is compared whole, as JSON.
- **P11's address** is read in `dbg-a` with `ip -o -4 addr show scope global` (the first
  IPv4 address; no address is written in the test), and the listener is
  `socat TCP-LISTEN:<port>,bind=<address>,fork,reuseaddr TCP:127.0.0.1:<port>`, so it binds
  beside Ollama's `127.0.0.1` socket on the same port. The test waits for it in `ss`'s
  listening sockets before it restarts `node-a` (`stop`, then `start`), stops it with
  `pkill -f` on that exact `TCP-LISTEN` argument in a `finally` (`dbg-a`'s own forwarder
  listens on another port, so it never matches), and waits for it to be gone. Recovery is
  health's 200 `ok` (the quarantine over and the check passed), then the gate probe admitted.
- **The order.** P10 and P11 run after P9; P7 stays last. P11 leaves `node-a` serving, so P7
  starts as before.

## 7. SPEC and ADR changes (with the code)

Following S3-R17, each PR carries the SPEC text for what it starts to enforce. S4a-1 adds a
module nothing calls yet, so it enforces nothing and carries no SPEC text; the check's rules
go in with S4a-3, which wires the monitor and so starts enforcing them (#148's pre-review,
issuecomment-7444376370):

- **S4a-1:**
  - **ADR-001 D7.** `ifaddr` joins the libraries, with the alternatives Q1 rejects. A
    dependency is in force once it is locked, so its ADR text goes with the lock.
- **S4a-3:**
  - **SPEC REQ-19, the check.** Which addresses are probed (every non-loopback address, IPv4
    and IPv6, link-local with its scope id), how each probe ends, the combining rule (Q5,
    Q6, Q7, Q18), the probe timeout (Q4) and the check's bound.
  - **SPEC REQ-19, the monitor.** The first check runs before the listener opens (Q2); the
    schedule, from each check's start (Q3); the staleness rule, 300 s plus the check's
    bound; `EXPOSURE_UNVERIFIED`'s `Retry-After` (Q8). Tests: X1 to X6, X8, X9.
  - **SPEC REQ-23.** `exposure_probe_timeout_s`; `exposure_fixture`, test mode only, like
    REQ-16's probe fixture (Q14).
  - **SPEC REQ-17.** Status reads Ollama on each request (Q13); its errors are fixed strings
    (§2.2). Tests: ST1 to ST5.
  - **SPEC REQ-18.** The two reasons, in REQ-18's order. Tests: add X5.
  - **SPEC REQ-5.** Unauthenticated test mode sees status in full (Q11).
  - **SPEC REQ-22.** `outcome: exposure` (Q9); status lines at `DEBUG` (Q12); the
    `exposure` event lines and their addresses (Q10).
  - **SPEC REQ-16 and REQ-19a.** Until S4b and S4c, status reports the staged `capacity` and
    `admin_state` (§2.2). REQ-19a: a random epoch is never the zero epoch, which stays the
    staged state's.
  - **SPEC §6.1, layer 4.** "Nothing is admitted until the check passes" becomes "no gated
    request is admitted until the check passes", as REQ-19 and §5 say.
- **S4a-4:**
  - **SPEC REQ-15.** The non-loopback rule as §2.6 gives it, and the listen-address forms
    (Q15). "In slices S1 to S3 that means loopback only" becomes history. Tests: add X7.
  - **TD-slice-1, TD-slice-2 and TD-slice-3:** "Exposure before S4a" and "Still not
    deployed" say S4a lifted the barrier (Appendix B).
- **S4a-5** (**done**):
  - **SPEC §8.3.** The topology (Q16) and the suites: P10 and P11 from S4a. S4a-5 also added
    `ppe/data/config` to the guard's data directories, P10 and P11 to the tests of REQ-17,
    REQ-18 and REQ-19, and to REQ-15 that the PPE no longer runs in test mode.
  - **ADR-001 §10, the S4a row.** Its tests become X1 to X9, ST1 to ST5 and P10, P11; X7 to
    X9, ST4, ST5, P10 and P11 are this TD's additions (health and the listen address had no
    ID in the row).
  - **SPEC §9.** The rulings on #37 (issuecomment-7444414522) and Q18's on #156
    (issuecomment-7449179975), as rows S4a-R1 to S4a-R18,
    in S4a's last code PR, as S3's rulings went in with S3's last.
  - **SPEC §8.3 "Models" and §10.** The PPE's capacity report from S4b becomes open
    question S4b-Q1: a probe fixture needs test mode, which the PPE no longer runs in.
  - **ADR-001 D11.** The lock directory can be changed only in test mode (REQ-12b); the PPE
    runs with the default.
  - **TD-slice-1 §6, and §8.6's "Ports", "Limits" and P7,** and **TD-slice-2 §6:** the
    PPE's old layout (`127.0.0.1:11437`, test mode, `fwd-a`, 4.0 CPUs and 5,952 MiB) is
    marked "until S4a-5", with a pointer to §6.

## 8. Tests to write (exact)

| id | test | REQ |
|---|---|---|
| X1 | `run_check` with fakes: one address of three `CONNECTED` → `exposed`, reason `connected`, that address in `exposed`; the same with another address `TIMEOUT` → still `exposed` (Q7). The monitor's `refusal()` → `OLLAMA_EXPOSED` with no `retry_after`; `health_reason()` → `ollama_exposed`; the `exposure` line is `ERROR` and names the address | 19 |
| X2 | Unverifiable listings → `unverified`, reason `listing_failed`: `ListingError`; any other exception; a listing that blocks past the deadline (its thread held on a `threading.Event` that is set only after the check has returned, so the check ends before the timeout plus `TIMING_BOUND_S`, not when the listing does); an empty list (Q6); only loopback addresses; an IPv6 link-local address with scope id 0; a KAME-form address whose embedded index differs from its scope id. A KAME-form address with scope id 0 is normalised (the index moves to `scope_id`, the group is cleared) and probed. `refusal()` → `EXPOSURE_UNVERIFIED` with `retry_after`; `health_reason()` → `exposure_unverified`. From S4a-4 (#159): the listing's thread is a daemon thread; a check that comes while an earlier listing still runs is `listing_failed` at once and starts no thread; a listing that raises a `BaseException` → `listing_failed`. From #164: a hung listing that ends while the same loop still runs, after which the next check lists again; one that ends after its loop has stopped but before it is closed, whose thread still ends at once | 19 |
| X3 | Timeouts: one probe of three `TIMEOUT` → `unverified`, reason `probe_timeout`. A probe that never returns: the check still ends within `2 × timeout + 1` s after its listing (plus `TIMING_BOUND_S`), the probe counted as `TIMEOUT`. The combined bound: a listing that is slow but succeeds, returning its addresses at `timeout_s − 2 × TIMING_BOUND_S` or earlier (so CI's timer slip can't turn it into `listing_failed`), then a probe that blocks past `2 × timeout + 1`: the whole check ends within `check_bound_s` (`3 × timeout + 1`) plus `TIMING_BOUND_S`, with the probe counted as `TIMEOUT` (a listing that blocks past `timeout_s` never reaches the probes, X2). With 70 addresses, at most 32 probes run at once. S4a-R18: IPv6 link-local timeouts with every other address refused → `local_only`, the timeouts in `failed`; with another `CONNECTED` → `exposed`; with nothing definite → `unverified`; plus a timeout on a global IPv6, an IPv4 or an IPv4 link-local address → `unverified`; a link-local `ERROR` → `unverified`; #199: a link-local `ENETDOWN` (and `WSAENETDOWN`) with another address refused → `local_only`, the error in `failed`; with another `CONNECTED` → `exposed`; with nothing definite → `unverified`; `ENETDOWN` on a global IPv6, an IPv4 or an IPv4 link-local address → `unverified`; any other link-local error name (`EHOSTUNREACH`, `ENETUNREACH`, `EADDRNOTAVAIL`, an exception's type, none) → `unverified`; with one probe thread, a refused address, then a link-local probe held past the deadline, then a link-local address never started → `unverified`, the last marked `not_started` (and without the unstarted one, `local_only`) | 19 |
| X4 | Incomplete checks → `unverified`: a probe `ERROR` (`EADDRNOTAVAIL`, reason `probe_error`, the errno name in `failed`; Q5); a probe that raises; `run_check`'s own failure (`check_failed`, and the line has the exception's type only). The staleness bound, with an injected clock: a `local_only` result whose check started `interval_s + check_bound_s` ago (316 s at the defaults) → `current()` is still `local_only`, and one tick later → `unverified`, measured from the check's **start**, not its end (a check that took 10 s goes stale at the same instant as one that took 0 s); `refusal()` then gives `EXPOSURE_UNVERIFIED` | 19 |
| X5 | HTTP, first-check gating and the refusals. The lifespan doesn't complete while the first check is blocked (driven by hand, with a probe held on an event), and completes once it ends. The listener's ordering, with a `ThreadServer` (not waited on) over an app whose exposed first check is held on an event: while it is held, uvicorn's `started` is false and no listener accepts, so a connect to the reserved port with a 0.5 s timeout is not accepted (refused on Linux and Windows, unanswered on macOS, per `reserve_socket`; either passes, an accepted connection fails); once released, the lifespan completes, `started` turns true and a gated request gets 503 `OLLAMA_EXPOSED`. Nothing is asserted about uvicorn's internals beyond `started`. Then: exposed → a gated `POST /api/chat` with a body → 503 `OLLAMA_EXPOSED`, no `Retry-After`, `X-Seriatim-Gate: refused`, `Connection: close`, the body never read, `fake_ollama` never contacted, the slot free, the line `outcome: exposure`; unverified → 503 `EXPOSURE_UNVERIFIED` with `Retry-After` equal to the body's `retry_after`. Both bodies validate against `ErrorEnvelope`. During the quarantine, exposed → `OLLAMA_EXPOSED`, not `NODE_STARTING`. Ungated `GET /api/tags`, `POST /api/pull` (admin), health and status are served while exposed. Health: 503 `degraded` with `ollama_exposed`, then `exposure_unverified`; with Ollama down and the quarantine too, `reasons` is exactly `["ollama_unreachable", "starting", "ollama_exposed"]` | 19, 18, 19a |
| X6 | Recovery, with an injected sleep and clock: exposed → the next check passes → the gated request is admitted, with no restart. The schedule is measured from each check's start: with checks that take 10 s on the injected clock, a pass's next check starts 300 s after that check started (the sleep is 290 s), and a non-pass's 30 s after (sleep 20 s); a check that outlasts `retry_s` is followed at once (sleep 0); over a simulated hour of passes, every gap between check starts is exactly `interval_s`, so no pass is ever in force longer than `interval_s + check_bound_s`; checks never overlap. The `Retry-After` follows the time to the next check. Lines: one `INFO` line for the first `local_only`, none for an unchanged pass, one `ERROR` per exposed check, one `WARNING` per unverified one | 19, 22 |
| X7 | Config, REQ-15 lifted: `0.0.0.0`, `::` and `192.0.2.10` are accepted with keys and without the flag; refused with no keys, and with the flag whatever the keys (S2-R2), each exit 2 naming `SERIATIM_NODE_LISTEN_HOST` and what is missing. `127.0.0.1` and `::1` are accepted in every mode. `localhost`, `example.com` and an IPv6 literal with a zone → exit 2. `LISTEN_PORT` equal to the upstream's port → exit 2. `main()` with keys and `0.0.0.0` passes that host to `uvicorn.run` (patched, as A4 does). From #164 (§2.6, "Fixed after S4a-4"): each refused form (IPv4 multicast, broadcast, reserved, link-local and "this network"; IPv6 IPv4-mapped, link-local, multicast and outside the global and unique-local prefixes), at its prefix's first and last addresses (and an interior one), with the addresses just outside each bound accepted or refused as their own form, → exit 2 in every mode, naming `SERIATIM_NODE_LISTEN_HOST` and the form; the global and unique-local prefixes' first and last addresses are accepted with keys. `main()` exits 2 on the upstream's default port in the environment, on both ports from the file, and on an IPv4-mapped host with keys | 15, 23 |
| X8 | The real address list and probe, on each OS of the test matrix (`ubuntu`, `windows`, `macos`): `system_addresses()` has no loopback address and no duplicate; every IPv6 link-local address has a scope id above 0 and its second group cleared; it contains the address the OS picks as the source of a UDP socket connected to `192.0.2.1` (which sends nothing), when the runner has a route. `run_check` with the real probe: a listener on `127.0.0.1` → `local_only`, within the probe timeout per round of 32 plus `TIMING_BOUND_S`, with nothing in `failed` but IPv6 link-local `TIMEOUT`s (S4a-R18; a macOS runner's `utun0` to `utun3`, which run to the full timeout) and IPv6 link-local `ENETDOWN` errors (#199; a Mac's down `nan0`), printed with their interfaces; the same port listening on `0.0.0.0` → `exposed`, with that source address among the accepting ones. The time of a refused probe is printed, so Windows' delay is on record | 19, 46 |
| X9 | The fixture: `SERIATIM_NODE_EXPOSURE_FIXTURE` without `ALLOW_UNAUTHENTICATED` → exit 2 naming it. A sidecar process with a fixture that says `connected` → `OLLAMA_EXPOSED` on a gated request and `ollama_exposed` in health; with `refused` everywhere, R1's `NODE_STARTING` and then 200 hold. A fixture rewritten between two checks (component level) changes the next result; a malformed one → `listing_failed` | 19, 23 |
| ST1 | `loaded_models`: the `/api/ps` response captured in `tests/fixtures/ollama-<pin>.json` → its `models` list, equal as JSON; an empty `models` list → `[]` with no error. `(None, error)` for a connect error, a timeout, 500, a body that isn't JSON, a number that overflows a float (`1e999`) or a lone surrogate escape (S4a-3), `[]`, `{}`, `{"models": {}}`, `{"models": [1]}` and a body over 1 MiB, each with its fixed error string; never `[]` | 17 |
| ST2 | `slot_doc` and `build_status`, with an admin view: a free slot (every holder field null); a held one (`path`, the raw `model`, `request_id`, `started_at` from the injected wall clock, `elapsed_s` from the injected monotonic clock); a draining one (`drain_remaining_s`); a stuck one (the holder kept); slots in the gate's order. `starting` follows the quarantine; `version` is the package's; `ollama.reachable` and `ollama.version` follow `/api/version` (200 with a version; down; 200 `{}`) | 17 |
| ST3 | Redaction: with an `infer` key, every slot's `path`, `model` and `request_id` are null and present, while `state`, `started_at`, `elapsed_s` and `drain_remaining_s` are not redacted; with an `admin` key and in unauthenticated test mode, everything is shown (Q11). Both documents have the same keys | 5, 17 |
| ST4 | The staged placeholders: `capacity` (until S4b-4; from S4b-4 the report `build_status` is given, shown as given to every key, and CP2 checks the sampler's through the route, TD-slice-4b Appendix B) is `source: unavailable`, `error: "capacity probe not built"`, `usable_bytes` and `basis` null, no devices, `measured_at` set; `admin_state` (until S4c-2c; from S4c-2c the switch's published state, redacted for `infer` and `control` keys, TD-slice-4c AS32) is online, epoch 32 zeros, revision 0, the rest null. Every document of ST1 to ST3, Ollama down included, validates against the contract's `NodeStatus` with `jsonschema`, `Capacity`'s `allOf` branches included (from S4b-4, with a replayed `none` report and an `unavailable` one) | 16, 17, 19a |
| ST5 | HTTP, `GET /seriatim/status`: no key → 401; a wrong key → 401; ambiguous → 400; `infer` → 200, redacted; `admin` → 200, in full; `POST` → 403 with `infer`, 405 with `admin`; `GET /seriatim/status/` → 404 with `admin`. The 200 has `X-Seriatim-Gate: ungated`, `X-Seriatim-Node`, `X-Request-Id`, and the `loaded_models` `fake_ollama` replays from the capture. With `fake_ollama` stalled, status answers before `health_probe_timeout_s` plus `TIMING_BOUND_S`, with `reachable: false` and `loaded_models: null`. Pool exhaustion: with every connection of the shared ungated client held by ungated requests `fake_ollama` keeps open, status still answers 200 within the same bound, with `reachable: true` and the captured `loaded_models` (it reads through `status_client`). The reverse: with status's `/api/ps` stalled by `fake_ollama`, a health probe started while it is stalled gets 200 within `TIMING_BOUND_S` of starting, **before** status's `/api/ps` deadline (asserted as an ordering, health's answer before status's, as HL8 does); this holds because `health_probe_timeout_s` (2 s) exceeds `TIMING_BOUND_S` (0.5 s on CI), and it fails if status shares health's one connection, where health would wait for status's read to time out. With `/api/version` answered and `/api/ps` stalled, status answers within the same bound with `reachable: true`, `loaded_models: null` and `loaded_models_error` set. Served during the quarantine and while exposed. Its line: `scope: infer` (`any` from S4c-2a, TD-slice-4c §2.4), the key's `client`, `model: null`, `outcome: ok`, written at `DEBUG` only (Q12). While a chat whose `model` is a lone surrogate escape (`"m\ud800"`) holds the slot, status answers 200 with the holder's `model` as `m` and U+FFFD, and the chat's body reaches `fake_ollama` unchanged (#209) | 17, 5, 22 |
| P10 | PPE, first a gated `POST /api/chat` with no key and one with a key in `keygen`'s format that no table holds: 401 `AUTH_MISSING` and `AUTH_INVALID`, each with `WWW-Authenticate: Bearer`, `X-Seriatim-Gate: ungated`, `X-Seriatim-Node`, the request's `X-Request-Id`, and an `ErrorEnvelope` with A6's fixed `error`, `retryable: false`, `replay_safe: true` and no `hint` (S4a-5's review). Then status through the sidecar with the `infer` and the `admin` key: each validates against `NodeStatus`; `loaded_models` equals the `models` of `/api/ps` read straight from Ollama (`DIRECT_URL`) just before; `ollama.version` equals Ollama's `/api/version`; `exposure` is `local_only`. While a streamed generation of its own holds the slot, the `admin` view shows its `path`, `model` and `request_id` and the `infer` view shows them as null | 17, 5, 19, 13 |
| P11 | PPE, exposure: a `socat` listener on the namespace's own address at Ollama's port, forwarding to `127.0.0.1:11435`, started with `docker compose exec -d` in `dbg-a` (Q17); `node-a` restarted → a gated request gets 503 `OLLAMA_EXPOSED` with `X-Seriatim-Gate: refused`, health 503 with `ollama_exposed`, status `exposure: exposed`. The listener stopped and `node-a` restarted → the gate probe is served once the quarantine ends. The listener is stopped whatever happens | 19, 18 |

### 8.1 Quality gates for this slice (CI output quoted in each PR)

- Every ID of TD-slice-1 to TD-slice-3 still passes.
- Combined line and branch coverage is at least 80 %.
- The mutation score on the changed files is at least 75 %, with every survivor explained.
  `exposure.py` keeps OS-specific code out of the module (the library does it, Q1), so the
  ubuntu mutation run can kill its mutants.
- `mypy --strict` passes on `node/seriatim_node`.
- X8 passes on all three operating systems. If a runner's interfaces make the `127.0.0.1`
  case `unverified`, that is a finding about real nodes: S4a-1 records the addresses and
  errors here ("Fixed by S4a-1"), and the rule is not loosened without a ruling.
  **Found by S4a-1** (#156, `macos-latest`): the node's own IPv6 link-local addresses on
  `utun0` to `utun3` time out, and every other address refuses. Q18 was ruled (a), as
  S4a-R18 (§2.1).
  **Found by #199** (a real macOS node, not CI's runners): `nan0` is down but keeps its
  link-local address, and its probe fails at once with `ENETDOWN`, so X8 was `unverified`
  (`probe_error`) there. Ruled (a) on #199: S4a-R18 extended to `ENETDOWN` on an IPv6
  link-local address (§2.1).

## 9. Delivery: the S4a PR series

| PR | Scope | IDs | Needs |
|---|---|---|---|
| S4a-1 | `exposure.py`: the address list, the probe, the check, the monitor and its schedule, the fixture; `ifaddr` in `node/pyproject.toml` and `uv.lock`; ADR D7 (§7) | X1–X4, X8 | this TD merged |
| S4a-2 | `status.py`: the document, `/api/ps`, slots, redaction, the staged placeholders | ST1–ST4 | this TD merged |
| S4a-3 | the wiring: `app.py` (first check, loop, health, the status route), `proxy.py` (the refusals), `gate.py` (the status scope), `config.py`'s two settings and `.env.example`, the harness, the process tests' fixture; SPEC REQ-5, REQ-16, REQ-17, REQ-18, REQ-19 (the check and the monitor), REQ-19a, REQ-22, REQ-23, §6.1 (§7) | X5, X6, X9, ST5 | S4a-1, S4a-2 |
| S4a-4 | REQ-15 lifted: load step 5 (§2.6); C5 and A4 (Appendix B); SPEC REQ-15; the "Exposure before S4a" notes; TD-slice-2's two table rows (from S4a-3); the listing's daemon thread (#159, §2.1) | X7 (and X2's #159 case) | S4a-3 |
| S4a-5 | the PPE with keys and a non-loopback listen address (Q16), P10 and P11 (Q17); SPEC §8.3, the ADR §10 row, SPEC §9's rulings; `Enforced: yes`. Closes #37. **Done** | P10, P11 | S4a-4 |

**Why this split.** mutmut mutates every changed Python file whole, and `proxy.py` and
`app.py` are the two largest modules, so the slowest runs. Only S4a-3 changes them, once each.
S4a-1 and S4a-2 add new modules, which are mutated alone and can be reviewed in parallel.
S4a-4 touches `config.py`, and `exposure.py` for #159's daemon listing (both small and
fast to mutate), and S4a-5 nothing under `node/`, so it has nothing to score.

**No guard is needed.** No setting is accepted before the code that reads it: the two
settings arrive with S4a-3, which wires the monitor. The listen address stays loopback-only
until S4a-4, which comes after the check is wired, so REQ-15 holds at every merge.
`config.py` is small and mutates fast, so changing it in both S4a-3 and S4a-4 costs little.

Each PR stays within 15 files and 150 KB (`uv.lock` excluded), and gets its own review.
With the settings, S4a-3 is the largest: four modules, `.env.example`, the harness, seven
test files, `SPEC.md` and this TD make 15. If it needs one more, X9's process case moves to
S4a-4, which already changes `test_config.py`. S4a-1 is now five files.

## 10. Questions for the maintainer

Each has options and a recommendation (**R**). **Every question is ruled:** the maintainer's
comment on #37 (issuecomment-7444414522) takes every R. Each ruling is recorded as S4a-Rn
for Qn, in the Ruling column. Q18 came later, from S4a-1's CI, and the maintainer ruled it (a)
on #156 (issuecomment-7449179975). SPEC §9's rulings table for S4a-R1 to S4a-R18 went in with
S4a's last code PR (S4a-5), with the rest of §7, as S3's went in with S3-4. Revision 2's
other changes answer #148's pre-review (issuecomment-7444376370); they are review fixes
within these rulings, not rulings: Q3 (a)'s intervals are now measured from each check's
start, and Q13 (a)'s reads go through a client of status's own. Revision 3's changes answer
the second pre-review (pullrequestreview-6206021376), within the same rulings.

| Q | Ruling | Question | Options | R |
|---|---|---|---|---|
| Q1 | S4a-R1: (a) | How are the interface addresses listed? The standard library has no per-interface address API on any of the three OSes: `socket.if_nameindex()` gives names and indices only, and `getaddrinfo(gethostname())` gives what the host name resolves to, not the interfaces | (a) `ifaddr` (pure Python, MIT, ctypes over `getifaddrs` and `GetAdaptersAddresses`), pinned and hash-locked; (b) `psutil.net_if_addrs()`, which S4b needs anyway for the service's process tree; (c) our own ctypes module for the same two calls; (d) the standard library only | **a.** It reports every IPv6 address with the OS's own `scope_id`, on Linux, macOS and Windows, with no OS branch in our code. psutil gives Linux and macOS link-local addresses as `…%eth0`, but its Windows addresses appear to carry no zone, and its Windows interface names are friendly names `socket.if_nametoindex` can't resolve (to confirm on `windows-latest` if (b) is chosen). (c) is the same code, ours to maintain, with Windows branches the ubuntu mutation run can't kill. (d) can't list the interfaces |
| Q2 | S4a-R2: (a) | When does the first check run? REQ-19: no gated request before it has passed | (a) in the lifespan, before the listener opens, so nothing is served until it ends (bounded, about one probe timeout); (b) at once, serving meanwhile, with gated requests getting `EXPOSURE_UNVERIFIED` until it ends; (c) as (b), but reported as `NODE_STARTING` while the quarantine lasts | **a.** No request ever sees a pending state, R1, R2 and P7 keep `NODE_STARTING`, and the quarantine hides the wait. Health is unreachable for those few seconds, as during any start. With (b), every restart answers `EXPOSURE_UNVERIFIED` before `NODE_STARTING`; (c) puts a starting reason on an exposure state |
| Q3 | S4a-R3: (a) | How soon is the check repeated after a result that isn't a pass? | (a) after 30 s, until a pass, then every 300 s; (b) every 300 s whatever the result | **a.** One transient timeout would otherwise refuse gated work for 5 minutes, and a fixed bind recovers within 30 s. A probe costs a few connects. REQ-19's 5-minute interval still bounds the window after a pass |
| Q4 | S4a-R4: (a) | The probe timeout? | (a) a setting, `SERIATIM_NODE_EXPOSURE_PROBE_TIMEOUT_S`, default 5 s, at most 30; (b) a fixed 5 s; (c) health's `health_probe_timeout_s` (2 s) | **a.** Windows reports a refused connect only after about 2 s (§2.1), so 2 s would time out on refused probes, and a node's network may need more. A setting follows `health_probe_timeout_s`'s precedent |
| Q5 | S4a-R5: (a) | A probe that fails for a reason other than refused or timeout (`EADDRNOTAVAIL`, `ENETUNREACH`, …), for example on an address that is going away? | (a) the check is incomplete: `unverified`; (b) the address is skipped, with a `WARNING` | **a.** REQ-19: "the check is incomplete … an uncertain check never counts as a pass". The 30 s retry (Q3) covers an address that is only briefly unusable. S5 and S6 record any address a real node can't probe |
| Q6 | S4a-R6: (a) | No non-loopback address at all? | (a) `unverified`, as a listing failure; (b) a pass: nothing can be reached | **a.** A listing that silently drops every address, a library or permission fault, must not pass, and a node with no LAN address has no remote client to serve. With (b) such a fault opens the gate |
| Q7 | S4a-R7: (a) | One address accepts and another times out? | (a) `exposed`; (b) `unverified` | **a.** The exposure is known. `OLLAMA_EXPOSED` is the stronger, non-retryable answer, and it names the fault to fix |
| Q8 | S4a-R8: (a) | `Retry-After` on `EXPOSURE_UNVERIFIED`? | (a) the seconds until the next check is due, at least 1; (b) `retry_after_s` (15) | **a.** It is when the answer can change. With Q3 (a) it is at most 30 |
| Q9 | S4a-R9: (a) | The log `outcome` for both refusals? | (a) `exposure`; (b) `exposed` and `exposure_unverified`; (c) `rejected` | **a.** It is the gateway's reroute reason (REQ-37) and S4d's refused count, as S3-R15 did for `num_ctx_limit`. The `exposure` event lines carry the state |
| Q10 | S4a-R10: (a) | Do the node's `exposure` log lines name the addresses? | (a) yes, the addresses that accepted or failed, in the local log only; (b) counts only | **a.** An operator fixing a bind needs to know which address answered. Health, status, envelopes and metrics never carry them (T12) |
| Q11 | S4a-R11: (a) | Status in unauthenticated test mode, where no key is presented? | (a) in full; (b) redacted, as for `infer` | **a.** In test mode every route passes, admin routes included (TD-slice-2 Q12), and the PPE runs with keys from S4a-5 (Q16), where both views are tested |
| Q12 | S4a-R12: (a) | The log level of a status line? | (a) `DEBUG` for a 200, like health, `ERROR` for an internal error; (b) `INFO` | **a.** The gateway polls status (S8), and a poll per node every few seconds would drown the request lines. Auth refusals of status stay `INFO`, as for every route |
| Q13 | S4a-R13: (a) | How fresh is status's Ollama data? | (a) read on each request (`/api/version` and `/api/ps` at once, each bounded by `health_probe_timeout_s`); (b) cached for a few seconds | **a.** Both are cheap, ungated reads, and a cache would show a model as loaded after it was unloaded. REQ-16's 5 s cache is for S4b's GPU probes, which are slow |
| Q14 | S4a-R14: (a) | How do process-level tests get a known exposure result? | (a) `SERIATIM_NODE_EXPOSURE_FIXTURE`, test mode only, like REQ-16's probe fixture; (b) no setting: process tests run the real check on the CI runner | **a.** Process tests (R1 to R9, A4) then don't depend on a runner's interfaces, which would turn `NODE_STARTING` into `EXPOSURE_UNVERIFIED` on any odd address. X8 runs the real check on all three OSes, and the PPE runs it too |
| Q15 | S4a-R15: (a) | Which non-loopback listen addresses are accepted? | (a) IP literals only, the wildcards included, without a zone, and never the upstream's port; (b) also host names | **a.** A name is resolved by uvicorn after the checks, so the check can't know what it binds; today's rule already takes literals only |
| Q16 | S4a-R16: (a) | How does the PPE run from S4a? | (a) as a node: keys generated by `ppe/ppe up` and never committed, no test mode, `node-a` on `0.0.0.0:11436` in the namespace, `fwd-a` removed (§6); (b) keys, but still test mode, so loopback and `fwd-a`; (c) unchanged, unauthenticated test mode | **a.** S4a is the first deployable slice, and TD-slice-2's Q16 put the PPE's keys here. Only (a) runs the non-loopback listen address, keys and the real check together, against real Ollama. Its cost is one PR (S4a-5) and a key on every P request |
| Q17 | S4a-R17: (a) | How does the PPE show an exposed node? | (a) P11: a `socat` listener on the namespace's address at Ollama's port, started and stopped with `docker compose exec` in `dbg-a`, with `node-a` restarted around it, as P7 restarts it; (b) a compose service for the listener, stopped by default; (c) no PPE case: the component tests only | **a.** It changes no compose configuration the guard checks, uses an image the PPE already pins, and proves the real check on a real bind. (b) adds a service the guard must allow; (c) leaves the real probe untested against a real exposure |
| Q18 | S4a-R18: (a) | A macOS node's own IPv6 link-local addresses on `utun0` to `utun3` time out (#156's CI), so under Q5 every check is `unverified` and a Mac node can't serve gated work. What counts? | (a) an IPv6 link-local `TIMEOUT` doesn't count once another address answered `REFUSED` or `CONNECTED`, and it stays in `failed`; (b) skip adapters named `utun*`; (c) never probe IPv6 link-local addresses; (d) keep the rule | **a.** A wildcard bind accepts on every address, so it still shows as `exposed`. The only bind it misses is one on a single tunnel's link-local address, which the LAN can't reach. No OS branch. (b) is an OS-specific name list; (c) drops the definite answers Linux and Windows give; (d) rules out Mac nodes. **Extended by #199** (option a, the maintainer, 2026-12-10): an `ENETDOWN` error on an IPv6 link-local address (a down interface such as a Mac's `nan0`) is discounted the same way; other errors and other addresses are unchanged |

## Appendix A — Data shapes

`GET /seriatim/status` with an `admin` key, one slot held (the PPE's model; `loaded_models`
shortened):

```json
{"node":"node-a","version":"0.1.0","starting":false,
 "admin_state":{"offline":false,"reason":null,"since":null,"changed_by":null,
                "epoch":"00000000000000000000000000000000","revision":0},
 "slots":[{"state":"held","path":"/api/chat","model":"qwen2.5:0.5b","request_id":"9f…",
           "started_at":"2026-12-05T10:00:00.123Z","elapsed_s":12.4,"drain_remaining_s":null}],
 "capacity":{"source":"unavailable","usable_bytes":null,"basis":null,"devices":[],
             "default_num_ctx":null,"kv_cache_type":null,"flash_attention":null,
             "measured_at":"2026-12-05T10:00:12.523Z","error":"capacity probe not built"},
 "loaded_models":[{"name":"qwen2.5:0.5b","model":"qwen2.5:0.5b","size_vram":0,"…":"…"}],
 "ollama":{"reachable":true,"version":"0.40.19","exposure":"local_only"}}
```

The same slot for an `infer` key:

```json
{"state":"held","path":null,"model":null,"request_id":null,
 "started_at":"2026-12-05T10:00:00.123Z","elapsed_s":12.4,"drain_remaining_s":null}
```

With Ollama down: `"loaded_models":null,"loaded_models_error":"ollama unreachable"` and
`"ollama":{"reachable":false,"version":null,"exposure":"local_only"}`.

The two refusals:

```json
{"error":"Ollama is reachable from the network on this node","error_code":"OLLAMA_EXPOSED",
 "retryable":false,"replay_safe":true,"source":"sidecar","node":"node-a"}
```

```json
{"error":"the node has not verified that Ollama is unreachable from the network",
 "error_code":"EXPOSURE_UNVERIFIED","retryable":true,"replay_safe":true,"retry_after":30,
 "source":"sidecar","node":"node-a"}
```

Health while exposed, the switch online: `{"status":"degraded","reasons":["ollama_exposed"]}`;
from S4c, with the switch offline too: `{"status":"offline","reasons":["ollama_exposed","offline_admin"]}` (REQ-18).

An `exposure` line, and a refused request's line:

```json
{"ts":"2026-12-05T10:00:00.456Z","level":"ERROR","event":"exposure","state":"exposed",
 "reason":"connected","port":11435,"probed":2,"exposed":["192.0.2.10"],"failed":[],
 "node":"node-a"}
```

```json
{"ts":"2026-12-05T10:00:01.002Z","level":"INFO","event":"request","request_id":"a1…",
 "method":"POST","path":"/api/chat","kind":"gated","scope":"infer","known":true,
 "client":"client-a","model":null,"outcome":"exposure","status":503,"slot_end":"none",
 "wait_ms":0.03,"hold_ms":null,"bytes_in":0,"bytes_out":178,"node":"node-a"}
```

## Appendix B — What S4a changes in S1's to S3's tests

- **The harness.** `start_sidecar` passes a monitor whose fake listing returns two
  documentation addresses that refuse, so every existing component test starts with a pass
  and the first check ends at once (S4a-3). `process_env` points
  `SERIATIM_NODE_EXPOSURE_FIXTURE` at a fixture whose addresses all refuse, so R1 to R9 and
  A4's process cases keep their behaviour (Q14).
- **C1** (`test_config.py`) compares `model_dump()` exactly, so its expected dict gains
  `exposure_probe_timeout_s: 5.0` and `exposure_fixture: None` (S4a-3, with the settings).
- **C5** (TD-slice-1) and **A4** (TD-slice-2) refuse `0.0.0.0` in every mode. From S4a-4
  they refuse it with no keys, and with the flag set; with keys and no flag it is X7's
  accepted case. Their rows say so (S4a-4).
- **K-OAS1** (`test_http.py`) checks the contract's `/seriatim/*` paths S1 serves itself
  (`S1_SERIATIM_PATHS`). It gains `/seriatim/status`, whose `x-seriatim-scope: infer` now
  agrees with `classify()` (S4a-3); both become `any` in S4c-2a (TD-slice-4c §2.4).
- **HL6** still holds: with a passing monitor, the reasons are unchanged. X5 adds the
  exposure reason after `starting`.
- **`test_authorise_reads_every_other_seriatim_route`** (`test_auth.py`) already covers a
  known `/seriatim/*` route with the `infer` scope (`ANY_KEY` from S4c-2a); it gains `classify("GET",
  b"/seriatim/status")` itself (S4a-3).
- **TD-slice-2 §4's** status row loses its "S4a:" prefix, and **§3 step 9** names the
  exposure codes as built (S4a-4; planned for S4a-3, moved for its file budget).
- **The P tests** send the `infer` key from `ppe/data/keys.json`, and the `admin` key for
  P4's pull and delete and for every gate probe (an unknown gated pair) (S4a-5, Q16). What each checks is unchanged. S0b's checks and the
  capture tool go straight to Ollama, so they need no key.
