# TD — Slice 4b: capacity reporting

**Status:** proposed; Revision 2. **Date:** 2026-12-07. The design for ADR-001 §10's S4b row
(issue #38, part of #30). Nothing here is ruled yet: §10 has 19 questions, each with options
and a recommendation, for the maintainer. Q1 is SPEC §10's open question S4b-Q1, carried over
with its options. Once ruled, the rulings are recorded as S4b-R1 to S4b-R19: S4b-Rn rules Qn.

Enforced: no

(The `td-test-ids` check, SPEC REQ-63, reads this line. S4b's code ships as the PRs in §9.
Each PR marks the tests of the IDs its §9 row gives it with `@pytest.mark.td("<ID>")`. The
**last** one, S4b-5, sets this line to `yes`, so from then on every ID of §8 must have a
passing test: M1 to M16, K-CAP1 and CP1 to CP6 in the `test` job, P12 in the `ppe` job.)

**Revision 2** answers the pre-review of revision 1, as review fixes, not rulings:
- **The recording no longer depends on the probes.** The capture tool runs a fixed raw-call
  script per platform, whole samples (A, apps, `/api/ps`, B) repeated N times, and replay
  serves a case's attempts as recorded (§2.1, §2.7, Appendix A); M15, CP5 and §9 follow.
  CP4 keeps only the real host's calls; its `auto` measurement is the new CP6, in S4b-3.
- **Hidden GPUs:** apps rows are validated against the unfiltered inventory, then the hidden
  devices' rows are dropped (§2.2, M8).
- **The deadline (Q3):** each command is also bounded by REQ-16's 2 s, the whole measurement
  by a setting whose recommended default is now 10 s, because one attempt can exceed 2 s on a
  slow driver; a command cut by the deadline is `capacity probe timed out`, never
  `nvidia-smi timed out` or a failed process query; mixed attempt sequences are defined, the
  last complete attempt deciding (§2.2, new Q19, M7).
- **`host.run`** reads with a bound, kills the process group or job, and waits with a bound; a
  call that never returns pins its thread, a stated risk (§2.1, §2.4, Q6, CP4).
- **Sanitisation:** model names, the recording's settings and failed runs' output are covered;
  placeholders are fixed-width and sort; M15 checks the committed fixtures (§2.7).
- **`which`** returns the resolved absolute path, searched on PATH only (§2.1, §2.4).
- **`ollama_service`:** a leading `-` is refused, and `systemctl` gets `--` (§2.4, §2.6, CP1);
  its macOS default is S6's `org.seriatim.ollama`, under either answer to Q8 (§2.6, §6, Q8).
- **M16** covers computed sizes and states its limit; `host.py`'s caps are `MIB`; its
  `config.py` part moves to S4b-4 (§2.4, §8, §9).
- **The ADR's T12 and T14 rows** are edited in §7 (S4b-1, S4b-4); Q16's cons name what an
  `infer` key sees.
- **Dependencies (Q15):** Metal's `pyobjc-core` and `pyobjc-framework-Cocoa`, and
  `types-psutil` for `mypy --strict`; REQ-16's and §7.4's Metal text moves to S4b-1.
- **Small items:** M8's "no `run` call"; the `MIG-` and index grammar (§2.6); the cache age on
  the monotonic clock and a hung thread's late result dropped (§2.1, M14); `measured_at` as
  the reported attempt's inventory B; §4's list completed; Appendix A's keys; Appendix B's P10.

**Implements:**
- SPEC REQ-16: the capacity probes (NVIDIA, Apple Silicon, `none`, `unavailable`), the
  context and cache settings, the 5 s freshness, the pluggable probe interface and the
  test-mode probe fixture (`SERIATIM_NODE_PROBE_FIXTURE`), replacing S4a's staged report;
- SPEC REQ-17: `capacity` in `GET /seriatim/status`, measured, beside what S4a serves;
- SPEC REQ-22 and REQ-23: the `capacity` log lines and the new settings;
- SPEC REQ-44 and REQ-46: no memory size or hardware assumption outside the probes, which
  are platform adapters; nothing but the probes depends on a GPU vendor;
- SPEC §8.1: the recorded probe fixtures, sanitised, with expectations written by hand.

**Architecture:** ADR-001 D7 (two new runtime libraries, Q15), D14 (measure now, admission
from it later: the report is information only), §6 (admission is untouched: status reads the
capacity, the gate never does), threat rows T12 (what status discloses, Q16) and T14 (the new
dependencies), residual risk 8 ("capacity is never invented").

**Not in this slice:**
- any use of the report for routing or admission: the gateway shows it in `/seriatim/nodes`
  (REQ-42; S8), and admission from it is the deferred "Measured fit" slice (D14);
- the node metrics `capacity_usable_bytes`, `capacity_source` and `device_memory_bytes`
  (REQ-67; S4d). S4d reads the sampler of §2.1 and needs nothing else from S4b;
- the local-only check that the sidecar's copies of Ollama's settings equal the service's
  own (REQ-53; S5, S6), and the install scripts that set them (REQ-57, REQ-58);
- recording Metal's behaviour under a LaunchDaemon (S6, SPEC §7.4);
- the durable admin switch (REQ-19a; S4c): status keeps S4a's staged `admin_state`.

**Deployable after S4b** as after S4a: the first node deploy still needs the install scripts
of S5 (Windows) or S6 (macOS). S4b changes no admission rule, so it adds no barrier.

## 1. Files

| # | File | Change |
|---|---|---|
| 1 | `node/seriatim_node/capacity.py` (new) | the report types, the `Host` interface, the recording and replay hosts, the probe selection, the sampler with its cache (§2.1) |
| 2 | `node/seriatim_node/nvidia.py` (new) | the NVIDIA probe: parsing, attribution, the fallbacks, the consistency check, `CUDA_VISIBLE_DEVICES` (§2.2) |
| 3 | `node/seriatim_node/apple.py` (new) | the Apple Silicon probe: unified memory, the budget, pressure (§2.3) |
| 4 | `node/seriatim_node/host.py` (new) | the real host: commands, the service's process tree, `sysctl`, Metal, `/api/ps` (§2.4) |
| 5 | `node/seriatim_node/status.py` | `build_status` takes the measured `capacity`; the staged report goes (§2.5) |
| 6 | `node/seriatim_node/app.py` | the sampler in the lifespan; status reads it beside Ollama (§2.5) |
| 7 | `node/seriatim_node/config.py` | the S4b settings and their load step (§2.6) |
| 8 | `node/pyproject.toml`, `pyproject.toml` and `uv.lock` | `psutil`, and `pyobjc-framework-Metal` on macOS, which brings `pyobjc-core` and `pyobjc-framework-Cocoa` into the lock (Q15); `types-psutil` in the root's `dev` group, for `mypy --strict` |
| 9 | `tools/capture_probes.py` (new), `tests/tools/test_capture_probes.py` (new) | records a node's raw calls by a fixed script and sanitises them (§2.7) |
| 10 | `tests/fixtures/probes/nvidia.json`, `apple.json`, `none.json`, `failure.json` (new) | the recorded fixtures, one file per group (Q14) |
| 11 | `tests/node/test_capacity.py`, `test_nvidia.py`, `test_apple.py`, `test_host.py` (new) | M1 to M16, K-CAP1, CP4, CP6 |
| 12 | `tests/node/test_status.py`, `test_http_status.py`, `test_config.py`, `test_process.py`, `harness.py` | ST4's capacity half, CP1 to CP3; the harness's replayed probe (Appendix B) |
| 13 | `tests/behaviour/test_sidecar.py`, `ppe/compose.yaml` | P12; `node-a`'s copy of `OLLAMA_CONTEXT_LENGTH` (§6) |
| 14 | `.env.example` | the S4b settings |
| 15 | `docs/SPEC.md`, `docs/adr/ADR-001-architecture.md` | §7, with the code each change describes |
| 16 | `docs/design/TD-slice-4a.md` | ST4's row and §2.2's `staged_capacity` marked "until S4b-4" (Appendix B) |
| 17 | `docs/design/TD-slice-4b.md` | the details fixed by the code, and `Enforced: yes` in S4b-5 |

**No contract change.** `contract/openapi.yaml`'s `Capacity` already has every field and
branch S4b fills: the four sources, the five bases, `devices`, `transition`, `warnings`,
`error`, the Apple fields, the context settings and `measured_at`, with `allOf` branches per
source. The arithmetic JSON Schema can't express (each device's `free_bytes` and
`usable_bytes` at most its `total_bytes`, and NVIDIA's top-level `usable_bytes` equal to the
largest device's) is the contract test K-CAP the schema's description names; this TD gives it
the ID K-CAP1. If Q16 is ruled (b), the contract changes after all (§10).

## 2. Modules and functions

### 2.1 `capacity.py`

#### The report

```python
Source = Literal["nvidia-smi", "apple-metal", "none", "unavailable"]
MIB = 1_048_576  # nvidia-smi and the wired limit give MiB (REQ-16); the only size constant


@dataclass(frozen=True)
class Device:  # one row of Capacity.devices; NVIDIA only
    index: int
    uuid: str
    name: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    ollama_used_bytes: int | None
    usable_bytes: int
    basis: Literal["free_plus_ollama", "free_plus_ps", "free_only"]


@dataclass(frozen=True)
class Measured:  # what a probe returns; the sampler adds the settings and `measured_at`
    source: Source
    usable_bytes: int | None = None
    basis: str | None = None
    devices: tuple[Device, ...] = ()
    transition: bool = False
    error: str | None = None  # set for `unavailable` only
    warnings: tuple[str, ...] = ()
    total_bytes: int | None = None  # apple-metal only
    wired_limit_mb: int | None = None  # apple-metal only
    memory_pressure: str | None = None  # apple-metal only
    pressure_error: str | None = None
    at: float | None = None  # wall time of the reported figures (NVIDIA: the attempt's inventory B)


def unavailable(error: str) -> Measured  # source unavailable, no figures, the fixed error
def report(m: Measured, context: Context, measured_at: str) -> dict[str, object]
```

`report` builds the `Capacity` document in the contract's order. A key whose branch the
contract doesn't name is left out (`transition` unless true, `warnings` unless any, the Apple
fields unless `apple-metal`), so every report validates against `Capacity` (CP2's check) and
K-CAP1. **`unavailable` is one shape** on every platform: `usable_bytes` and `basis` null, no
devices, an `error` from §4's fixed list. `Context` is the three settings of REQ-16
(`default_num_ctx`, `kv_cache_type`, `flash_attention`), reported in every report, the
`unavailable` and `none` ones included, null when unset (§2.6).

#### The `Host` interface (REQ-16, "pluggable probes")

Every probe reads the machine through one interface, so a probe is pure logic over it, and a
fixture can stand in for the machine:

```python
class Host(Protocol):
    platform: str  # sys.platform, or the recording's
    def which(self, name: str) -> str | None  # the absolute path found on PATH, or None
    def run(self, argv: Sequence[str], timeout_s: float) -> Ran  # argv[0]: a path `which` gave
    def api_ps(self, timeout_s: float) -> PsRead  # Ollama's /api/ps, read now
    def service_tree(self, service: str) -> Tree  # the Ollama service's process tree
    def sysctl(self, name: str) -> int | SysctlMissing | SysctlFailed
    def metal(self) -> Metal | None  # None: Metal can't be read


@dataclass(frozen=True)
class Ran:
    exit_code: int | None  # None: timed out (and killed)
    stdout: str
    overflow: bool = False  # stdout passed OUTPUT_CAP: killed, and the output is malformed


@dataclass(frozen=True)
class Tree:
    pids: frozenset[int]
    error: str | None  # set when the tree couldn't be read: attribution is unavailable
    names: Mapping[int, str]  # each PID's executable basename, for the cross-check log


@dataclass(frozen=True)
class Metal:
    has_unified_memory: bool
    recommended_max_working_set: int
```

`PsRead` is `status.loaded_models`'s result, `(list | None, error | None)`, so the probe
reads `/api/ps` with S4a's strict rules and fixed errors. A probe is a function
`(host, settings, deadline) -> Measured` and never raises: any exception inside it becomes
`unavailable` with the error `capacity probe failed: <type>`, and an `ERROR` line with the
type only (§2.8). The probe for a new platform is one more such function and one row of the
selection (below); the gate and the router never change (REQ-46).

**The deadline.** `deadline` is a monotonic instant. Each command's timeout is the smaller of
`COMMAND_TIMEOUT_S` (2 s, REQ-16's figure) and what is left (`run(argv, min(2, deadline -
now))`), and a step that would start with nothing left ends the probe (§2.2, "The deadline";
Q3). A command whose timeout was what was left, and which ran out, was **cut** by the
deadline; one that ran out its own 2 s **timed out**. The two are reported differently (§2.2).

**A call that never returns pins its thread.** Every command has a timeout and is killed with
its process group (§2.4), but some calls can't be bounded from Python: a Metal call that never
returns, or an in-process read (`psutil`, `/proc`, `sysctl`) of a process stuck in the kernel
in uninterruptible sleep. The measurement's thread then never ends. (`run` itself never pins
it: a child that no kill reaches, such as `nvidia-smi` in uninterruptible sleep in a hung
driver, is abandoned with its reader after a bounded wait, §2.4.) The sampler
answers `capacity probe timed out` from then on, at once and without starting another thread
(below), until that thread returns, which for such a call means until the sidecar restarts
(Q6's risk).

#### Recording and replay

```python
class RecordingHost:  # wraps a Host, and records each call's answer under its kind
class ReplayHost:  # answers each call from a recording
def load_recording(path: Path) -> Recording  # strict; a malformed file is a ReplayError
```

A **recording** is JSON (Appendix A): the `platform`, the settings in force
(`cuda_visible_devices`, `cuda_device_order` and `ollama_service`), and the answers in two
parts, named by the kinds of call:
- **`once`**, the calls a measurement makes at most once, keyed: `which` by command name,
  `service_tree`, `sysctl` by OID name, and `metal`;
- **`attempts`**, a list of whole samples, each the four calls of one NVIDIA attempt in
  REQ-16's order: `inventory_a` and `inventory_b` (a `run` of `INVENTORY`), `apps` (a `run`
  of `APPS`) and `api_ps`. A `run` is named by its query (argv's second element); the first
  `INVENTORY` run of an attempt is `inventory_a`, the second `inventory_b`.

`ReplayHost` answers a `once` call from its key, and the calls of the probe's *k*-th attempt
from the *k*-th recorded attempt, in order: a call out of that order (an `apps` before
`inventory_a`, say) or past the last recorded attempt raises `ReplayError`, as does a `once`
key the recording lacks. **Each measurement replays from the start**, so a sidecar running on
a fixture measures the same thing every time. `ReplayError` becomes `unavailable`
(`capacity probe failed: ReplayError`), which the M tests assert never happens for a good
fixture (M15). A replayed timeout (`exit_code: null`) returns at once: a fixture never
sleeps; whether it was a cut or a timeout is told by the injected clock, as in M7.

**The recording doesn't depend on the probes.** `tools/capture_probes.py` (§2.7) records a
fixed script of raw calls, not what a probe asks for, so it works from S4b-1, before
`nvidia.py` and `apple.py` exist. A probe that stops early (the first attempt agrees, or an
inventory fails) uses a prefix of the recorded attempts; the rest are left unused, which
replay allows after the last attempt used, and nowhere else. A `once` answer the probe
doesn't ask for (the script's `which` on `darwin`, say) is allowed too. Each fixture case
states `attempts_used`, the number of recorded attempts its replay reaches, which M15
checks.

#### Which probe runs (Q2)

```python
def select(host: Host, choice: ProbeChoice) -> Probe
```

`SERIATIM_NODE_CAPACITY_PROBE` is `auto` (the default), `nvidia-smi`, `apple-metal` or
`none` (Q2):
- **`auto`:** on macOS (`platform == "darwin"`), the Apple probe, which itself decides
  between `apple-metal` and `none` (§2.3). Anywhere else, the NVIDIA probe when `nvidia-smi`
  is on PATH, otherwise `none`. A Linux or Windows host with no `nvidia-smi` is a host with
  no supported GPU, as REQ-16's `none` describes;
- **`nvidia-smi` or `apple-metal`:** that probe, always. A pinned NVIDIA probe with no
  `nvidia-smi` on PATH is `unavailable` (`nvidia-smi not found`), never `none`, so an
  operator who pins it learns that a GPU node lost its tool, instead of seeing "no GPU";
- **`none`:** `source: none` without running anything.

The selection is read at each measurement, from the host (so `which` is a `once` call,
recorded and replayed like any other). The NVIDIA probe runs the path `which` returned.

#### The sampler (REQ-16, "Freshness"; Q5, Q6)

```python
class CapacitySampler:
    def __init__(
        self,
        measure: Callable[[float], Measured],  # synchronous, given its deadline
        context: Context,
        log: RequestLog,
        *, timeout_s: float, max_age_s: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None
    async def get(self) -> dict[str, object]  # the Capacity document
    def last(self) -> dict[str, object] | None  # for S4d's metrics: the cached report
```

- **On demand, with a 5 s cache** (Q5). `get()` returns the cached report while it is at most
  `max_age_s` old, its age measured on the monotonic `clock` from the instant the
  measurement's result reached the loop, never from `measured_at` (a wall-clock string that
  can step). Otherwise it starts a measurement. A failed measurement (`unavailable`) is
  cached like any other, so a failing node runs its probe at most once per 5 s however often
  status is polled.
- **One measurement at a time.** Requests that arrive while a measurement runs wait for that
  one; none starts a second. So `nvidia-smi` runs at most once per 5 s per node, however often status is
  polled.
- **In a thread of its own** (Q6). The probe is synchronous code: it runs in a **daemon**
  thread started for the measurement, which hands its result back with the event loop's
  `call_soon_threadsafe` and never waits for the loop to take it, as S4a's listing does after
  #159 and #164 (TD-slice-4a §2.1, step 1). The loop's side sets an `anyio.Event` the waiters
  await.
- **Bounded.** A waiter waits at most `timeout_s + GRACE_S` (`GRACE_S` is 0.5 s): every
  command in the probe has its own timeout inside the deadline, so the thread normally ends
  by then. If it hasn't (a Metal call that never returns, say), the waiters get
  `unavailable` with `capacity probe timed out`, which is cached as any report is. While that
  thread still runs, no new one starts, and each `get()` past the cache answers
  `capacity probe timed out` at once, as S4a's check answers `listing_failed` while an
  earlier listing still runs. If it never returns, that lasts until the sidecar restarts
  (above, "A call that never returns").
- **A late result is dropped.** When a thread the waiters gave up on finally hands its result
  back, the result is discarded, not cached: it describes a moment older than the timeout
  report that replaced it. The thread's end only clears the "still running" mark, so the next
  `get()` past the cache starts a fresh measurement (M14).
- **Cancellation.** A waiter that is cancelled (its client went away) only stops waiting; the
  measurement goes on and its result is cached for the next request.
- **`measured_at`** is the moment the reported figures describe: the probe's `at` when it
  sets one (NVIDIA: the wall clock when the reported attempt's inventory B returned, §2.2,
  which for a fallback is the last complete attempt's B, not the end of the measurement),
  otherwise the wall clock when the measurement ended (Apple, `none`, `unavailable`).

### 2.2 `nvidia.py` (REQ-16, NVIDIA)

```python
def probe(host: Host, settings: NvidiaSettings, deadline: float, clock: Clock) -> Measured
# clock: the monotonic time for the deadline, and the wall time for `Measured.at`
def parse_inventory(stdout: str) -> list[InventoryRow]  # raises Malformed
def parse_apps(stdout: str) -> list[AppRow]  # raises Malformed
def parse_visible(value: str | None, order: str | None) -> Visible  # raises ValueError (§2.6)
```

#### The commands (Q12)

```python
INVENTORY = ("nvidia-smi",
             "--query-gpu=index,uuid,name,memory.total,memory.used,memory.free,pci.bus_id",
             "--format=csv,noheader,nounits")
APPS = ("nvidia-smi",
        "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
        "--format=csv,noheader,nounits")
```

REQ-16's inventory query plus `pci.bus_id` (Q12), which the index rule needs. Each output is
read as UTF-8 (undecodable bytes replaced), one row per non-empty line, fields split on `,`
and stripped:
- **an inventory row** has at least 7 fields: the first two are `index` and `uuid`, the last
  four `memory.total`, `memory.used`, `memory.free` and `pci.bus_id`, and `name` is what lies
  between, joined back with `,`, so a name with a comma still parses. The three memory fields
  must be decimal integers; anything else (`[N/A]`, `[Not Supported]`, a sign) makes the
  inventory **malformed**. So does a repeated UUID or index;
- **an apps row** has at least 4 fields: `gpu_uuid` and `pid` first, `used_memory` last, and
  `process_name` between, joined with `,` (a Windows path may hold one). `pid` must be a
  decimal integer. `used_memory` is an integer, or a bracketed value (`[N/A]`, and any other
  `[...]` such as `[Insufficient Permissions]`), which is **unknown** (Q12). A row with fewer
  fields, or a `gpu_uuid` not in the **unfiltered** inventory A, makes the process query
malformed (a row on a device `CUDA_VISIBLE_DEVICES` hides is well-formed, below).

#### One sample

One attempt is REQ-16's four steps, in order:
1. **Inventory A** (`run(INVENTORY)`). A timeout at its own 2 s or a non-zero exit is
   **fatal**: `unavailable` (`nvidia-smi timed out`, `nvidia-smi exited <code>`); a malformed
   or overflowing one too (`malformed nvidia-smi output`). An inventory with no rows is
   `unavailable` (`nvidia-smi listed no devices`): a host with `nvidia-smi` and no device is
   not "no GPU" but a broken one.
2. **Processes** (`run(APPS)`). Three outcomes, kept apart: **succeeded and empty** (exit 0,
   no rows); **failed** (a timeout at its own 2 s, or a non-zero exit: attribution
   unavailable for every device); **malformed** (fatal: `unavailable`, `malformed nvidia-smi
   output`).
3. **Ollama's view** (`api_ps`): `Σ size_vram` over `/api/ps`'s models, or failed.
4. **Inventory B**, as step 1.

**A step cut by the deadline** (§2.1) is none of these: not `nvidia-smi timed out`, not a
failed process query that would earn a fallback basis, not a failed `/api/ps`. The attempt is
**incomplete**, and "The deadline" below decides. A fatal step ends the measurement at once
with its error, whatever earlier attempts gave: a tool that fails is reported as failing.

The service tree (`service_tree(settings.ollama_service)`) is read once per measurement,
before the first attempt, and reused by every attempt.

#### Which devices (REQ-16, "Which devices"; Q10, Q11)

The visible set comes from `SERIATIM_NODE_CUDA_VISIBLE_DEVICES`, parsed at load (§2.6):
- **unset:** every device of the inventory;
- **empty, or exactly `-1`:** `source: none` with the warning `CUDA_VISIBLE_DEVICES hides
  every GPU`, and `nvidia-smi` is never run;
- **full UUIDs** (`GPU-` and the whole UUID, compared case-insensitively): the inventory rows
  with that `uuid`;
- **indices** (only with `SERIATIM_NODE_CUDA_DEVICE_ORDER=PCI_BUS_ID`, Q11): the inventory
  sorted by `pci.bus_id` (compared as text, case-insensitively), and index *n* is the *n*-th
  row. `nvidia-smi`'s own `index` is never used for this;
- **an entry that matches nothing** (a UUID not in the inventory, an index past its end):
  `unavailable`, `CUDA_VISIBLE_DEVICES entry matches no device`;
- **a `MIG-` entry:** `unavailable`, `MIG devices are not supported`. It is well-formed, so
  load accepts it (§2.6); the probe refuses it.

**The order.** Each inventory and the process query are first parsed and validated
**unfiltered**: field counts, integers, repeated UUIDs or indices, and every apps row's
`gpu_uuid` against inventory A's full list. Only then is the filter applied, to inventory A,
inventory B and the apps rows: a hidden device's rows are dropped, so a process on a hidden
GPU is neither malformed nor counted (M8). From there on a device outside the set is never
reported, checked or counted, the consistency check compares the visible devices only, and
"one visible device" (the fallback below) counts after the filter. An index entry maps
through the unfiltered inventory's bus-id order.

#### Whose memory (REQ-16, "Whose memory it is")

- **The tree** is `Tree.pids`. A row counts as Ollama's only if its `pid` is in it. A row
  whose executable is named like Ollama but whose PID is outside the tree is another process
  (M2).
- **The names are a cross-check only.** A PID in the tree whose basename (case-insensitive,
  after the last `/` or `\`) is not one of `OLLAMA_EXECUTABLES` (`ollama`, `ollama.exe`,
  `ollama_llama_server`, `ollama_llama_server.exe`) is still counted, and is logged once per
  PID (§2.8).
- **Attribution is unavailable for a device** when the tree has an error, when the process
  query failed, or when any of the tree's rows on that device has unknown `used_memory`.
  Otherwise `ollama_used` is the sum of the tree's rows on the device (0 with none: an idle
  GPU is normal).
- **The cross-check.** With one visible device, if `/api/ps`'s `Σ size_vram > 0` and no tree
  row has memory, the sample counts as a transition (retried; Q4, Q18).

#### Usable memory, per device

| case | `ollama_used_bytes` | `usable_bytes` | `basis` |
|---|---|---|---|
| attribution available | the tree's sum | `min(total, free + ollama_used)` | `free_plus_ollama` |
| unavailable, one visible device, `/api/ps` read | `min(Σ size_vram, total − free)` | `min(total, free + ollama_used)` | `free_plus_ps` |
| unavailable, more than one visible device | null | `free` | `free_only`, with a warning naming the device's index |
| unavailable, `/api/ps` failed | null | `free` | `free_only` |

The process figures and the `/api/ps` credit are never added together for one device.

**The node's figure.** `usable_bytes` is the largest device's `usable_bytes`, and `basis` is
that device's; a tie goes to the lowest `index`. Every device is listed, in `index` order.

#### The consistency check (REQ-16, "The sample is not atomic"; Q4)

A and B agree when they list the same UUIDs with the same totals, and on every device
`memory.used` and `memory.free` each differ by at most 1 % of that device's total (compared
in integers: `100 × |a − b| ≤ total`). The figures reported come from B.

Each complete attempt has one outcome, in this order of tests:
- **lists differ:** the device lists (UUIDs) or totals of A and B differ;
- **figures differ:** the lists agree, but some `memory.used` or `memory.free` is outside 1 %;
- **check failed:** the inventories agree, but a check fails (`ollama_used ≤ min(used_A,
  used_B)` on a device, or the cross-check above);
- **agreed:** none of these. The report, from this attempt; the measurement ends.

Any other outcome is retried, **up to 3 retries** (Q4): at most 4 attempts, each a full
sample (A, processes, `/api/ps`, B), within the deadline. **If no attempt agreed, the last
complete attempt decides** (Q19), whatever the earlier ones gave:
- **lists differ:** `unavailable`, `inventory changed` (no device set to report);
- **figures differ:** every device reports from that attempt `free_bytes = min(free_A,
  free_B)`, `used_bytes = max(used_A, used_B)`, `usable = free_bytes`, `basis: free_only`, and
  the report has `transition: true`;
- **check failed:** that attempt is reported with attribution unavailable (the fallback
  above), with the warning `attribution cross-check failed`, and `transition` is not set
  (Q18).

So figures differing on attempts 1 to 3 and a check failing on attempt 4 give the Q18
fallback; figures differing on attempts 1 to 3 and the device lists differing on attempt 4
give `inventory changed`; the reverse orders give a transition. A fatal step on any attempt
ends the measurement with its own error (above). M7 tests each.

**The deadline.** An attempt starts only if the deadline hasn't passed; each command's timeout
is the smaller of 2 s and what is left (§2.1). If the deadline cuts an attempt short, that
attempt is incomplete and ignored, and the last **complete** attempt decides as above. If no
attempt completed, the result is `unavailable`, `capacity probe timed out`. So the deadline
shortens the retries; it never turns a measured disagreement into a failure, nor a cut
command into a tool failure. One attempt is three `nvidia-smi` runs and an `/api/ps` read: at
about 0.7 s per run, as some Windows drivers take, an attempt needs over 2 s, which is why
Q3's recommended default is 10 s.

### 2.3 `apple.py` (REQ-16, Apple Silicon)

```python
def probe(host: Host, deadline: float) -> Measured
PRESSURE = {1: "normal", 2: "warn", 4: "critical"}
```

In order, the first rule that applies:
1. **Unified memory.** `host.metal()`. If it gives a `Metal`, unified memory is its
   `has_unified_memory`. If it is None (the binding isn't installed, its import fails, or
   `MTLCreateSystemDefaultDevice()` returns None), unified memory is `sysctl
   hw.optional.arm64 == 1`; `SysctlMissing` (an unknown OID) means "not Apple Silicon".
   Without unified memory, `source: none`. A failed read of `hw.optional.arm64` other than a
   missing OID, with Metal unreadable, is `unavailable` (`hw.optional.arm64 unreadable`).
2. **The total.** `sysctl hw.memsize` → `total_bytes`. Unreadable: `unavailable`
   (`hw.memsize unreadable`).
3. **The wired limit.** `sysctl iogpu.wired_limit_mb` → `wired_limit_mb`: the value (0 when
   unset), or null when the read fails or the OID is missing, which is not a probe failure.
4. **The budget:**
   - `wired_limit_mb > 0`: `usable_bytes = min(wired_limit_mb × MIB, total_bytes)`,
     `basis: wired_limit`, whether Metal is readable or not;
   - else, Metal readable: `usable_bytes = recommended_max_working_set`,
     `basis: recommended_working_set`;
   - else: `unavailable` (`no GPU budget: wired limit unset and Metal unreadable`). There is
     no fallback to a fraction of RAM.
5. **Pressure.** `sysctl kern.memorystatus_vm_pressure_level` through `PRESSURE`. Any other
   value, or a failed read: `memory_pressure: null` and `pressure_error` (`pressure level <n>
   not mapped`, or `pressure level unreadable`). The rest of the report stands.

`devices` is always empty. Memory other programs use is not subtracted (REQ-16, "The
limitation").

### 2.4 `host.py` (the real host)

The only module with OS calls. Each method is short, and every branch a fixture can't reach
is listed in §8.1's survivors.

`OUTPUT_CAP = 1 * MIB` and `PS_BODY_CAP = 1 * MIB` are the module's two caps, written through
`MIB` (M16); `KILL_WAIT_S` (1 s) bounds every wait after a kill.

- **`which`:** the absolute path of the first match, or None, resolved once per measurement.
  It searches the entries of `PATH` only, skipping empty and relative entries, and on Windows
  tries each `PATHEXT` extension; it never searches the current directory (Windows'
  `shutil.which` can, unless `NoDefaultCurrentDirectoryInExePath` is set, so it isn't used).
  `run` executes that path as `argv[0]`, never a bare name, and never through a shell.
- **`run`:** `subprocess.Popen(argv, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL)`, no shell,
  in a process group of its own: `start_new_session=True` on POSIX; on Windows
  `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`, with the child assigned at once to a job
  object of its own (`CreateJobObjectW`, `AssignProcessToJobObject` through `ctypes`).
  - **Bounded reads.** A reader thread reads `stdout` in chunks of 64 KiB into a buffer until
    end of file or until the buffer passes `OUTPUT_CAP`; the caller waits for it at most
    `timeout_s`. The output is never held whole beyond the cap.
  - **Kill the tree.** On a timeout, or once the cap is passed, the whole group is killed
    (`os.killpg(pgid, SIGKILL)`; `TerminateJobObject`), so a grandchild that holds the pipe
    dies with the child. Then the reader and `wait()` are each given at most `KILL_WAIT_S`.
    A timeout returns `Ran(None, "")`; the cap returns `Ran(<code>, "", overflow=True)`.
  - **Bounded waits.** If, after the kill, the pipe still hasn't closed or the child hasn't
    been reaped within `KILL_WAIT_S` (a process in uninterruptible sleep in a hung driver
    holds both until it wakes), `run` returns as above and **abandons** the child and its
    reader, a daemon thread. While an abandoned child is still alive, `run` starts nothing and
    returns `Ran(None, "")` at once, so a driver that hangs every `nvidia-smi` leaves one
    stuck process, not one per measurement, and the report says `nvidia-smi timed out` until
    it clears.
  - **Limits.** On Windows, a grandchild started in the instant between `Popen` and the job
    assignment escapes the job; `nvidia-smi` starts none. `stderr` goes to `DEVNULL`: it never
    reaches a log or the report.
- **`api_ps`:** a synchronous `httpx.Client` of the probe's own (one connection, every phase
  bounded by the time left, `Accept-Encoding: identity`, a `PS_BODY_CAP` read cap), so the
  probe never borrows the status, health or ungated client (Q6). Its result goes through
  `status.loaded_models`.
- **`service_tree`** (Q8):
  - **Windows** (Service Control Manager): `psutil.win_service_get(service).pid()`. A
    missing service or a stopped one (PID 0 or None) is the error `Ollama service not
    found`;
  - **Linux** (systemd): `systemctl show --property=MainPID --value -- <unit>` through `run`,
    with `--` so the unit can never be read as an option (load also refuses a leading `-`,
    §2.6); 0 or a failure is `Ollama service not found`. The unit's cgroup comes from
    `/proc/<pid>/cgroup`'s unified-hierarchy line (hierarchy ID 0, no controllers), and
    its `cgroup.procs` under `/sys/fs/cgroup` adds every PID in it. A host without the unified hierarchy (cgroup v1)
    gets the tree without the cgroup's PIDs and the warning `cgroup v1: re-parented
    runners are not found`;
  - **macOS:** not built under Q8 (a): the Apple probe never reads a tree, and the NVIDIA
    probe is never selected on macOS by `auto`. A pinned `nvidia-smi` on macOS gets the error
    `service lookup is not supported on this platform`, so attribution is unavailable;
  - **the tree:** that PID, plus `psutil.Process(pid).children(recursive=True)`, plus the
    cgroup's PIDs. `NoSuchProcess` for one process skips it; `AccessDenied` anywhere makes
    the tree's error `Ollama's process tree is not readable`. Names come from
    `Process.name()`, under the same rules.
- **`sysctl`** (Q17): `sysctlbyname` through `ctypes` on macOS, reading an integer of the
  size the OID gives (4 or 8 bytes). `ENOENT` is `SysctlMissing`; any other errno or size
  is `SysctlFailed`. On other platforms every call is `SysctlFailed`.
- **`metal`:** inside a `try`, `import Metal`; `Metal.MTLCreateSystemDefaultDevice()`; None,
  an `ImportError` or any exception gives None; otherwise its `hasUnifiedMemory()` and
  `recommendedMaxWorkingSetSize()`. The import happens in the measurement's thread, on first
  use.

### 2.5 `status.py` and `app.py`

- **`status.build_status`** gains a keyword `capacity: Mapping[str, object]` and puts it where
  `staged_capacity` was; `staged_capacity` and `CAPACITY_NOT_BUILT` are removed. Nothing in
  the document is redacted for capacity (Q16).
- **The lifespan** builds the sampler, as it builds the monitor: `create_app(…,
  capacity: CapacitySampler | None = None)`; None builds the real one, over `host.RealHost`,
  or over `ReplayHost(load_recording(probe_fixture))` when `probe_fixture` is set (test mode
  only, §2.6). The sampler's first measurement happens on the first status request, not at
  startup, so nothing about it delays the listener (REQ-19's first check stays the only
  startup wait).
- **The status handler** reads Ollama (`read_ollama`, as S4a) and the capacity (`sampler.get()`)
  **at the same time**, in one task group, then the gate. So status answers within the larger
  of `health_probe_timeout_s` and `capacity_probe_timeout_s + GRACE_S`, never their sum.
- **`create_app` refuses `probe_fixture` outside test mode** (`ConfigError`, the same
  message as `load_settings`), as it refuses the exposure fixture (TD-slice-4a §2.3).
- **Health is unchanged.** Capacity is information (REQ-16, D14): no probe outcome changes
  health, admission or a refusal.

### 2.6 `config.py`

Load step 6 (test mode only) gains `probe_fixture`; a new step 6a checks the S4b settings:
- **`cuda_visible_devices`** (`str | None`), parsed by `nvidia.parse_visible` (Q10):
  - unset; empty or exactly `-1` (no device); a comma-separated list of either full UUIDs
    and `MIG-` entries, or decimal indices, without spaces, empty entries or repeats. The
    grammar:
    - a **UUID entry** is `GPU-` then 8-4-4-4-12 hex digits; a **`MIG-` entry** is `MIG-`
      then 8-4-4-4-12 hex digits, the form current drivers list. Both prefixes are matched
      case-sensitively, the hex digits in either case; any other `MIG-` form (the older
      `MIG-GPU-<uuid>/<gi>/<ci>`) is text;
    - an **index** is `0` or a digit 1 to 9 followed by digits: no sign (`+1` and `-1` in a
      list are refused), no leading zero (`00`, `01` are refused);
    - a **repeat** is two entries naming the same thing: UUIDs and `MIG-` entries compared
      case-insensitively, indices by value;
  - **exit 2**, naming `SERIATIM_NODE_CUDA_VISIBLE_DEVICES`, for anything else: a signed
    number in a list, a leading zero, text, a UUID prefix (CUDA accepts it; Seriatim does not,
    REQ-16), a mixture of indices and UUIDs, a repeat, and indices without
    `SERIATIM_NODE_CUDA_DEVICE_ORDER=PCI_BUS_ID` (Q11);
- **`cuda_device_order`:** unset, `PCI_BUS_ID` or `FASTEST_FIRST` (CUDA's two values).
  It is the sidecar's copy of the service's `CUDA_DEVICE_ORDER`, as REQ-53 checks (§7);
- **`ollama_context_length`:** an integer, 1 or more; **`ollama_kv_cache_type`:** a string of
  1 to 32 characters from `[a-z0-9_]`; **`ollama_flash_attention`:** a boolean in pydantic's
  forms (`true`, `false`, `1`, `0`, …). Each unset by default, and reported as null;
- **`ollama_service`:** 1 to 256 characters, no control characters, and not beginning with
  `-` (exit 2: it is passed to `systemctl`, §2.4). The default is the service the install
  script creates, as REQ-16 names it: `seriatim-ollama` on Windows, `ollama.service` on Linux
  and, on macOS, S6's launchd label `org.seriatim.ollama` (SPEC §7.4). On macOS it depends on
  Q8: under (b) the launchd lookup reads it; under (a) no probe reads it, and it stays only
  as the copy REQ-53's check compares with the installed service, which a default of
  `ollama.service` would fail on every Mac;
- **`capacity_probe`:** `auto`, `nvidia-smi`, `apple-metal` or `none`; default `auto` (Q2);
- **`capacity_probe_timeout_s`:** a float, `0 < t ≤ 30`, default 10 (Q3 (d); 2 under (c)).

The settings arrive in S4b-4, the PR that reads them (§9), as S4a's did.

### 2.7 `tools/capture_probes.py` (Q13)

Run by the operator on a node with the sidecar's package installed (`seriatim-node`'s venv),
never by CI against hardware:

```
python tools/capture_probes.py --out <file> [--attempts N] [--service NAME]
```

It drives `RealHost` through a `RecordingHost` by a **fixed raw-call script**, chosen by
platform alone, with no probe logic, so it runs from S4b-1 (§9):
- **every platform:** `which("nvidia-smi")`;
- **NVIDIA** (not `darwin`, `nvidia-smi` found): `service_tree(--service)`, then `--attempts`
  whole samples (default 8, at most 32), each `inventory_a`, `apps`, `api_ps`,
  `inventory_b` in REQ-16's order with REQ-16's 2 s per command, so a transition, if one
  happens, is caught inside an attempt as the probe would see it;
- **Apple** (`darwin`): `metal()`, then `sysctl` of `hw.optional.arm64`, `hw.memsize`,
  `iogpu.wired_limit_mb` and `kern.memorystatus_vm_pressure_level`;
- **neither** (no `nvidia-smi` off `darwin`): nothing more; the recording is the CPU-only
  host's `none`.

The recording's settings are `--service` (by default §2.6's default for the platform) and the
`SERIATIM_NODE_CUDA_VISIBLE_DEVICES` and `SERIATIM_NODE_CUDA_DEVICE_ORDER` of the tool's
environment, checked by §2.6's rules. The script records every device unfiltered; the probe
applies the filter on replay.

Replay serves the recorded attempts in order (§2.1), so a case replays exactly what the node
answered; the probe uses as many attempts as it needs. The tool then **sanitises** the
recording before writing it. It knows the columns of the two queries it ran, so it rewrites
fields, never free text; a successful run's output it can't parse stops the tool with an
error naming the call, and nothing is written:
- device names become `gpu-0`, `gpu-1`, … in `index` order;
- UUIDs become fixed-width placeholders, `GPU-00000000-0000-0000-0000-` and the device's
  position as 12 hex digits (`…-00000000000a` for the eleventh), so every placeholder is a
  valid 8-4-4-4-12 UUID at any device count; `MIG-` UUIDs the same way under `MIG-`. One map
  serves every call **and the recording's settings**: the UUIDs in `cuda_visible_devices`
  go through it, and `ollama_service` becomes `ollama-service`;
- bus ids become `00000000:<nn>:00.0`, `<nn>` two hex digits in the original bus-id order, so
  the placeholders sort as the originals did up to 256 devices, as text and as numbers;
- PIDs become small integers, consistently, so tree membership survives;
- process paths keep their basename and its case; the directories become a fixed placeholder,
  `C:\placeholder\` for a drive path and `/placeholder/` otherwise, always lower-case
  whatever the original's case, so no user name's spelling or case pattern survives;
  `which`'s path the same way;
- `/api/ps` keeps only `name`, `size` and `size_vram` of each model, and each name becomes
  `model-0`, `model-1`, … in order of first appearance, consistently across attempts;
- the output of a failed run (a non-zero exit, a timeout or an overflow) is **dropped**:
  its `stdout` is recorded as `""`. No probe reads a failed run's output (§2.2), and its text
  is free-form, so it can't be sanitised by rule;
- memory figures are kept: they are the data.

**Checking the sanitising.** CP5 drives the tool over a fake host whose answers hold known
names, UUIDs, paths, user names and model names, and checks that none survives. M15 checks the
**committed** fixtures themselves: every UUID, bus id, device name, model name, PID and path
directory in them is of the placeholder forms above, and every failed run's `stdout` is empty.

It prints the sanitised file and a summary for the operator to check before it is committed.
The recording goes into a fixture file as one case, with an `expected` report the PR's author
writes by hand from the raw figures (SPEC §8.1, "Independent expectations"), never from the
probe under test.

### 2.8 Logging (REQ-22; Q17)

- **`event: capacity`**, written when the report's `source`, `basis`, `error`, `transition`
  or set of warnings changes from the previous measurement's (and for the first): `WARNING`
  for `unavailable` or `transition: true`, `INFO` otherwise. It carries `source`, `basis`,
  `error`, `warnings` and `usable_bytes`; no PIDs, paths or device names.
- **`event: capacity_tree_name`**, `INFO`, once per PID per process lifetime: a PID in
  Ollama's tree whose basename is not one of `OLLAMA_EXECUTABLES`, with that basename.
- **A probe that raised:** `ERROR`, `event: capacity`, with the exception's type only.
- The probe's commands, their `stderr`, and the `/api/ps` body are never logged.

## 3. Request flow

Admission is unchanged: TD-slice-4a §3's table holds as it is. Only `GET /seriatim/status`
(step 7) changes:

| step | in the status handler | since |
|---|---|---|
| 1 | read `/api/version` and `/api/ps` (`read_ollama`) **and** `sampler.get()`, at once | S4a, **S4b** |
| 2 | the principal → `full` (REQ-5) | S4a |
| 3 | `gate.starting()`, `gate.slots()`, `gate.now()` | S4a |
| 4 | `build_status(…, capacity=…)`; 200 | S4a, **S4b** |

`sampler.get()`, in order: a cached report at most 5 s old → it; a measurement already
running → wait for it; a hung thread from an earlier measurement → `capacity probe timed out`
at once; otherwise start one and wait for it, at most `capacity_probe_timeout_s + GRACE_S`.

**At startup** nothing changes: the sampler is built in the lifespan and measures nothing
until the first status request.

## 4. Error mapping

S4b adds no HTTP error. Every probe failure is in the document, `source: unavailable` with a
fixed `error`; status still answers 200 (REQ-17, TD-slice-4a §2.3). The errors:

| condition | `error` |
|---|---|
| a pinned NVIDIA probe, no `nvidia-smi` on PATH | `nvidia-smi not found` |
| an inventory query timed out at its own 2 s (not cut by the deadline), or `run` refused while an abandoned `nvidia-smi` lives (§2.4) / exited non-zero | `nvidia-smi timed out` / `nvidia-smi exited <code>` |
| an inventory or process query malformed, or past `OUTPUT_CAP` | `malformed nvidia-smi output` |
| an inventory with no rows | `nvidia-smi listed no devices` |
| device lists or totals differ on every attempt | `inventory changed` |
| a `MIG-` entry in `CUDA_VISIBLE_DEVICES` | `MIG devices are not supported` |
| an entry matching no device | `CUDA_VISIBLE_DEVICES entry matches no device` |
| `hw.memsize` unreadable | `hw.memsize unreadable` |
| `hw.optional.arm64` unreadable (not missing) with Metal unreadable | `hw.optional.arm64 unreadable` |
| no raised wired limit and Metal unreadable | `no GPU budget: wired limit unset and Metal unreadable` |
| no attempt completed within the deadline (a command cut by it included); the measurement past `timeout_s + GRACE_S`; a thread still running | `capacity probe timed out` |
| an exception in the probe | `capacity probe failed: <type>` |

The warnings, each a fixed string: `CUDA_VISIBLE_DEVICES hides every GPU` (with `none`);
`attribution unavailable on device <index>: more than one visible device` (`free_only`);
`attribution cross-check failed` (Q18); `cgroup v1: re-parented runners are not found`;
`attribution unavailable: <tree error>`, for each of the tree's errors below.

The tree's errors (`Tree.error`, §2.4) are not a report's `error`: each makes attribution
unavailable on every device (the fallback of §2.2), and the report carries it in the warning
above:
- `Ollama service not found` (the service manager has no such service, or it is stopped);
- `Ollama's process tree is not readable` (`AccessDenied` anywhere in the tree);
- `service lookup is not supported on this platform` (a pinned NVIDIA probe on macOS, Q8).

The Apple probe's `pressure_error`, beside a report that stands: `pressure level <n> not
mapped`, `pressure level unreadable`.

## 5. Behaviour fixed in this TD

- **Nothing is invented** (REQ-16, residual risk 8). Every figure is read from a tool, a
  `sysctl`, Metal or `/api/ps`, or is null. `MIB` is the only size in the probes' code and
  defaults (the caps of `host.py` are written as multiples of it), and M16 checks that.
- **Status still answers 200** whatever the probe does, within the larger of its two bounds
  (§2.5), never their sum.
- **The probe can't be multiplied by polling:** at most one measurement per 5 s, one at a
  time (§2.1).
- **Capacity never touches admission or health** (D14, ADR §6).
- **The report's shape never depends on the key** (REQ-5): capacity is shown in full to both
  scopes (Q16).
- **A fixture can only stand in for the machine in test mode,** and a sidecar listening
  beyond loopback is never in test mode (S2-R2), so a node's report is always measured.

## 6. Configuration

| key | rule |
|---|---|
| `capacity_probe` | `auto` (default), `nvidia-smi`, `apple-metal` or `none` (Q2) |
| `capacity_probe_timeout_s` | float, `0 < t ≤ 30`, default 10 (2 if Q3 is ruled (c)): the whole measurement, retries included; each command also stops at 2 s (Q3) |
| `ollama_service` | the Ollama service's name, not beginning with `-`; default `seriatim-ollama` on Windows, `ollama.service` on Linux, `org.seriatim.ollama` on macOS, where under Q8 (a) only REQ-53's check reads it (Q8, §2.6) |
| `cuda_visible_devices` | unset, empty, `-1`, full UUIDs and `MIG-` entries, or indices; equal to the service's `CUDA_VISIBLE_DEVICES` (REQ-53); otherwise exit 2 (Q10) |
| `cuda_device_order` | unset, `PCI_BUS_ID` or `FASTEST_FIRST`; indices need `PCI_BUS_ID` (Q11) |
| `ollama_context_length` | integer ≥ 1, or unset; reported as `default_num_ctx` |
| `ollama_kv_cache_type` | `[a-z0-9_]{1,32}`, or unset; reported as `kv_cache_type` |
| `ollama_flash_attention` | boolean, or unset; reported as `flash_attention` |
| `probe_fixture` | a path, test mode only (`ALLOW_UNAUTHENTICATED=true`); otherwise exit 2 (REQ-16) |

The cache age (5 s), the retries (3), the per-command 2 s and the 1 % tolerance are not
settings: REQ-16 fixes them. Tests change the sampler's clock and age through `create_app(capacity=…)`.

**The PPE** (Q1). `node-a` keeps running as a node (S4a-R16), with the real probes: in its
Linux container there is no `nvidia-smi`, so `auto` reports `source: none`, which is what a
CPU-only host really reports. `compose.yaml` gains one variable on `node-a`,
`SERIATIM_NODE_OLLAMA_CONTEXT_LENGTH: "2048"`, equal to `ollama-a`'s `OLLAMA_CONTEXT_LENGTH`,
so P12 sees a configured setting reported. The guard allows it as it is: it checks service
keys, mounts and limits, not variables.

## 7. SPEC and ADR changes (with the code)

Following S3-R17, each PR carries the SPEC text for what it starts to enforce:

- **S4b-1:**
  - **ADR-001 D7.** `psutil` (the service's process tree, REQ-16; the alternatives in Q15)
    and `pyobjc-framework-Metal` (macOS only, Q15), with the `pyobjc-core` and
    `pyobjc-framework-Cocoa` it brings, join the libraries; `types-psutil` joins the dev
    tools. A dependency is in force once it is locked, so its ADR text goes with the lock.
  - **ADR-001 §7, T14** (supply chain). Its scope gains the four new runtime packages, three
    of them macOS-only wheels, hash-locked in `uv.lock` like the rest and updated only by
    reviewed Dependabot PRs; its residual risk gains "native-code wheels run inside the
    sidecar's process on every node (`psutil`; PyObjC on macOS)".
  - **SPEC REQ-16, Apple, and §7.4** if Q15 is ruled (a): REQ-16's "the optional
    `pyobjc-framework-Metal` dependency, which the macOS install script adds" becomes a
    dependency of every macOS install, and §7.4's "installs the `macos` extra" line goes. The
    lock makes it a dependency in S4b-1, so the text changes with it (docs with the code).
  - **SPEC §8.1, "Probe fixtures".** The capture tool and its fixed raw-call script (§2.7),
    the fixtures' layout as one file per group (Q14), and derived cases marked as such
    (Q13).
- **S4b-2:**
  - **SPEC REQ-16, NVIDIA.** The inventory query with `pci.bus_id` (Q12); bracketed values
    (Q12); "up to 3 times" read as three retries within the deadline (Q4); the last complete
    attempt deciding when none agreed (Q19), a check that fails on it reported as the
    fallback with a warning (Q18); an inventory with no rows; apps rows validated before the
    `CUDA_VISIBLE_DEVICES` filter.
    Tests: M1 to M8.
- **S4b-3:**
  - **SPEC REQ-16, Apple and `none`.** A failed `hw.optional.arm64` read (not a missing OID)
    with Metal unreadable is `unavailable`. The selection (Q2). Tests: M9 to M13, M15, M16,
    K-CAP1, CP6.
- **S4b-4:**
  - **SPEC REQ-16.** "Until S4b" becomes history; the freshness rule as §2.1 gives it (Q5);
    the timeout as a setting bounding the whole measurement, with REQ-16's 2 s kept per
    command (Q3); the service managers built, and `SERIATIM_NODE_OLLAMA_SERVICE`'s macOS
    default kept for REQ-53 (Q8); no redaction of capacity (Q16). Tests: add CP1 to CP3.
  - **SPEC REQ-23.** The S4b settings of §6. `SERIATIM_NODE_CUDA_DEVICE_ORDER` is new (Q11).
  - **SPEC REQ-22.** The `capacity` lines (Q17).
  - **SPEC REQ-5.** Capacity is not redacted for `infer` keys (Q16).
  - **SPEC REQ-53.** The local-only check also compares `CUDA_DEVICE_ORDER` (Q11) and the
    sidecar's `ollama_service` with the installed service's name. S5 and S6 build it.
  - **ADR-001 §7, T12** (information disclosure). Its mitigation gains "capacity is shown
    whole to every key (TD-slice-4b Q16)", and, under Q16 (a), its residual risk gains "an
    `infer` key sees each GPU's UUID, model name and per-device used memory, so it can watch
    other programs' GPU use on the node over time". Status starts serving the report in
    S4b-4, so the row changes with it.
  - **TD-slice-4a:** ST4's row and §2.2's `staged_capacity` say "until S4b-4" (Appendix B).
- **S4b-5:**
  - **SPEC §8.3 "Models" and §10.** S4b-Q1 is ruled (Q1): the PPE reports `source: none`
    from the real probes; P12 joins the suites and REQ-16's tests.
  - **ADR-001 §10, the S4b row.** Its tests become M1 to M16, K-CAP1, CP1 to CP6 and P12;
    K-CAP1, CP1 to CP6 and P12 are this TD's additions (the row names K-CAP without an ID,
    and had no settings, wiring, runner or PPE test).
  - **SPEC §9.** The rulings, as rows S4b-R1 to S4b-R19, in S4b's last code PR.

## 8. Tests to write (exact)

Every M test replays recorded fixtures through `ReplayHost` (§2.1), with a fixed clock, so
none needs a GPU and each runs on all three operating systems. Each fixture case's `expected`
report is written by hand (SPEC §8.1); the test compares the probe's whole report with it,
the context settings and `measured_at` aside.

| id | test | REQ |
|---|---|---|
| M1 | NVIDIA, one device, attribution available: an idle GPU (no process rows) → `free_plus_ollama`, `ollama_used_bytes` 0; Ollama's tree using memory → `usable = min(total, free + ollama_used)`; another process using memory → that memory stays out of `usable`. Each shape at two memory sizes (Q13), so no size is special. Figures are MiB × 1 048 576 | 16 |
| M2 | NVIDIA, whose memory: a PID outside the tree with an Ollama executable name is not counted; a tree PID with another basename is counted, and its `capacity_tree_name` line is written once; Windows full-path, mixed-case process names match by basename; a re-parented runner found through the cgroup's PIDs counts (Linux); a process that exits while the tree is read is skipped | 16, 22 |
| M3 | NVIDIA, attribution unavailable, one visible device: `used_memory` `[N/A]` with `/api/ps` read → `free_plus_ps`, `ollama_used = min(Σ size_vram, total − free)`; with `/api/ps` failing → `free_only`; mixed numeric and `[N/A]` rows of the tree on the device → the fallback, never the two figures added; `[Insufficient Permissions]` treated as `[N/A]` (Q12) | 16 |
| M4 | NVIDIA, more than one device: every device listed in `index` order; the node's `usable_bytes` is the largest device's, and its `basis` that device's; a tie → the lowest index; `[N/A]` on two visible devices → each `free_only`, with a warning naming it | 16 |
| M5 | NVIDIA, the process query: succeeded and empty → attribution available with 0; failed (non-zero exit; a timeout at its own 2 s) → the fallback; cut by the deadline → the attempt is incomplete, never the fallback; malformed (too few fields; a `gpu_uuid` not in the inventory) → `unavailable`, `malformed nvidia-smi output`. A `process_name` holding a comma parses | 16 |
| M6 | NVIDIA, the service tree: the service not found → attribution unavailable (the fallback) with the warning `attribution unavailable: Ollama service not found`; `AccessDenied` on a descendant → the same, with its own error in the warning; the cross-check (one device, `Σ size_vram > 0`, no tree memory) → retried, then the fallback with `attribution cross-check failed` and no `transition` (Q18) | 16 |
| M7 | NVIDIA, consistency: A and B within 1 % → figures from B; figures differ once, then agree → the second attempt's report; differ on all 4 attempts → `min`/`max`, `free_only`, `transition: true`; device lists or totals differing on every attempt → `unavailable`, `inventory changed`; `ollama_used > min(used_A, used_B)` → retried; a 1 % boundary case each side; mixed sequences, the last complete attempt deciding (Q19): figures differ on attempts 1 to 3 and a check fails on 4 → the Q18 fallback; a check fails on 1 to 3 and figures differ on 4 → `transition: true`; figures differ on 1 to 3 and the lists differ on 4 → `inventory changed`; lists differ then figures differ on the last → `transition: true`; a fatal inventory exit on attempt 2 after a differing attempt 1 → `nvidia-smi exited <code>`; a deadline (injected clock) that ends after two attempts → the second attempt decides, and one that ends inside the first → `capacity probe timed out`; an inventory cut by the deadline → `capacity probe timed out`, and one that runs out its own 2 s → `nvidia-smi timed out` | 16 |
| M8 | NVIDIA, `CUDA_VISIBLE_DEVICES`: full UUIDs select their devices (any case); indices with `PCI_BUS_ID` map through the bus-id order in a fixture whose `nvidia-smi` index order differs from it; an unmatched UUID or index → `unavailable`; a `MIG-` entry → `unavailable`, `MIG devices are not supported`; empty and `-1` → `none` with the warning, and `nvidia-smi` never run (the replay host sees no `run` call; selection's `which` is allowed); a multi-GPU fixture restricted to one device counts as one visible device for the fallback; a process on a hidden GPU (its `gpu_uuid` in the unfiltered inventory, outside the set) → the sample is not malformed, the row is dropped and counts nowhere; a `gpu_uuid` in neither → `malformed nvidia-smi output` | 16 |
| M9 | Apple, Metal readable: wired limit 0 → `recommended_working_set`; raised → `wired_limit`, `min(limit × MIB, hw.memsize)`, at a limit above and below `hw.memsize`; `wired_limit_mb` reported as read, and null when its read fails (not a probe failure) | 16 |
| M10 | Apple, Metal unreadable (each of: binding missing, import failing, no device): limit raised → `wired_limit`; unset → `unavailable` with no fraction-of-RAM figure; unified memory from `hw.optional.arm64 = 1`; `hw.optional.arm64` missing → `none`; its read failing otherwise → `unavailable`; `hasUnifiedMemory` false → `none`; `hw.memsize` unreadable → `unavailable` | 16 |
| M11 | Apple, pressure: 1, 2, 4 → `normal`, `warn`, `critical`; 0, 3 and 8 → null with `pressure_error`; a failed read → null with `pressure_error`; the rest of the report unchanged in each | 16 |
| M12 | Selection (Q2): `auto` on a `darwin` recording → the Apple probe; on `win32` and `linux` with `nvidia-smi` → NVIDIA, without → `none` (nothing run); pinned `nvidia-smi` without the tool → `unavailable`, `nvidia-smi not found`; pinned `none` → `none` with no call; `apple-metal` pinned on `linux` → the Apple probe, whose failed `sysctl`s give `unavailable` | 16 |
| M13 | Failures (`failure.json`): inventory non-zero exit, timeout, malformed (wrong field count, a non-integer, `[N/A]` in a memory field, a repeated UUID), no rows → `unavailable` with the fixed errors of §4, `usable_bytes` and `basis` null, no devices; a probe that raises → `capacity probe failed: <type>` and an `ERROR` line with the type only | 16, 22 |
| M14 | The sampler (fake measure, injected clocks): a second `get()` within 5 s returns the cached report without measuring, and one after 5 s measures, the age read from the monotonic clock (a wall clock stepped back or forward changes nothing); ten concurrent `get()`s start one measurement; a cancelled waiter doesn't stop it, and the next `get()` gets its result; an `unavailable` report is cached too; a measurement held past `timeout_s + GRACE_S` → `capacity probe timed out`, cached, and while its thread is still held a later `get()` answers the same at once and starts no thread; when that held thread finally returns, its late result is dropped (the cached `capacity probe timed out` stays until it ages out) and the next `get()` past the cache measures afresh; the thread is a daemon thread, and a result handed back after the loop has stopped or closed is dropped without blocking; the context settings appear in every report, null when unset; `measured_at` is the probe's `at` when set (a fake NVIDIA result whose `at` is earlier than the measurement's end reports `at`), else the end of the measurement. The `capacity` line: once for an unchanged report, again on a change, `WARNING` for `unavailable` | 16, 22 |
| M15 | The fixtures themselves: every case of the four files loads strictly; its replay makes no call without a recorded answer, uses its recorded attempts as a prefix of exactly `attempts_used` (unused attempts only after it), and takes every call of an attempt in REQ-16's order; the committed fixtures are sanitised (§2.7, "Checking the sanitising"): every UUID, bus id, device name, model name, PID and path directory is of §2.7's placeholder forms, including the settings' `cuda_visible_devices` and `ollama_service`, and every failed run's `stdout` is empty; each shape of M1, M9 and M10 appears at two memory sizes; a derived case names the recording it came from and its edit (Q13) | 16 |
| M16 | No memory size in the probes or their defaults (REQ-44): an AST scan of `capacity.py`, `nvidia.py`, `apple.py` and `host.py` (from S4b-3), and `config.py` (added in S4b-4), finds no integer of 1 MiB or more other than `MIB`'s own definition, counting both literals and constant expressions folded from literals alone (`1024 * 1024`, `1 << 20`, `2 ** 20`, `0x100000`); a size written through `MIB` (`1 * MIB`) passes. No default of a capacity setting is a size. **Its limit:** a size computed from a non-constant name or read from a string (`int("1048576")`) is not seen; review covers those | 16, 44 |
| K-CAP1 | The arithmetic of every report every M test produces, and of every status document of CP2: each device's `free_bytes` and `usable_bytes` at most its `total_bytes`; on NVIDIA the node's `usable_bytes` equals the largest device's, and its `basis` that device's, the lowest index on a tie. Every report validates against `Capacity` with `jsonschema`, its `allOf` branches included | 16 |
| CP1 | Config: each S4b setting's default (C1's dict gains them), `ollama_service`'s on each platform; `CUDA_VISIBLE_DEVICES` forms accepted (unset, empty, `-1`, UUIDs in either case, `MIG-` with a full UUID, indices with `PCI_BUS_ID`) and refused with exit 2 naming the variable (a UUID prefix, `MIG-GPU-…/0/0`, a negative or `+1` entry in a list, `00` and `01`, text, mixed indices and UUIDs, a repeat including `0,00` and one UUID in two cases, indices without `PCI_BUS_ID` or with `FASTEST_FIRST`); the other settings' bounds; `ollama_service` beginning with `-` → exit 2 naming it; the real host's `systemctl` argv puts `--` before the unit (a recording `run`); `SERIATIM_NODE_PROBE_FIXTURE` without `ALLOW_UNAUTHENTICATED` → exit 2 naming it, and `create_app` refuses it too | 16, 23 |
| CP2 | HTTP, `GET /seriatim/status` with a replayed sampler: `capacity` is the fixture's report, the same for an `infer` and an `admin` key (Q16), validated against `NodeStatus`; two requests within 5 s show the same `measured_at`; with the sampler held, status answers within `capacity_probe_timeout_s + GRACE_S` plus `TIMING_BOUND_S` with `capacity probe timed out`, and with Ollama stalled as well, within the larger bound, not the sum; health answers at once throughout and its reasons never change with capacity; a gated request is admitted while a measurement runs | 16, 17, 5 |
| CP3 | Process: a sidecar started with `SERIATIM_NODE_PROBE_FIXTURE` (test mode) reports the fixture's capacity in status; the harness's default fixture (`none.json`'s case) gives every process test a known report, so a development host with a GPU doesn't change R1 to R9 | 16, 23 |
| CP4 | The real host on each OS of the test matrix, no probe involved: `which` of the test's Python returns an absolute path, `which` of a name found only in the current directory returns None; `run` of a command that sleeps past its timeout returns `Ran(None, "")` within the timeout plus `KILL_WAIT_S` plus `TIMING_BOUND_S`, and the child is gone; `run` of a child that starts a grandchild holding the pipe and sleeping, then exits, returns within the same bound with both gone; `run` of a child writing 2 × `OUTPUT_CAP` returns `overflow=True` without holding more than the cap plus a chunk; Metal is read and printed (`macos`), so its behaviour on the runner is on record; on `macos`, `sysctl("hw.memsize")` is a positive integer and an unknown OID is `SysctlMissing` | 16, 46 |
| CP5 | The capture tool, no probe involved: driven over a fake host, on each platform's script, it records the script's calls in order, `--attempts N` whole samples; `ReplayHost` serves the written recording's answers back, call for call, equal to the sanitised answers; names, UUIDs (fixed-width, valid past 10 devices), PIDs, bus ids (ordered past 10 devices), model names, paths and the settings are replaced consistently (tree membership and bus-id order survive); a failed run's output is dropped; no original name, UUID, user name or path, in any case, is left in the output; an unparseable successful output writes nothing | 16 |
| CP6 | The real probes on each OS of the test matrix: `auto` measures through `RealHost` and the report validates against `Capacity` (on a runner with no GPU: `none` on `ubuntu` and `windows`; `apple-metal` or `unavailable` on `macos`, printed with its error, so Metal's behaviour under the runner is on record) | 16, 46 |
| P12 | PPE: status through the sidecar with the `infer` key → `capacity` is `source: none`, `usable_bytes` and `basis` null, no devices, `default_num_ctx` 2048 (compose's value), `kv_cache_type` and `flash_attention` null, `measured_at` within the request's window; it validates against `NodeStatus`; a second status within 5 s has the same `measured_at` | 16, 17 |

### 8.1 Quality gates for this slice (CI output quoted in each PR)

- Every ID of TD-slice-1 to TD-slice-4a still passes. ST4's staged-capacity half is replaced by
  CP2 (Appendix B); its `admin_state` half stays until S4c.
- Combined line and branch coverage is at least 80 %.
- The mutation score on the changed files is at least 75 %, with every survivor explained.
  `nvidia.py`, `apple.py` and `capacity.py` are pure over the `Host` interface, so the ubuntu
  run can kill their mutants. `host.py`'s Windows and macOS branches can't be reached on
  ubuntu; each survivor there is listed by line in S4b-1's PR.
- `mypy --strict` passes on `node/seriatim_node`. `psutil` ships no types: `types-psutil`, a
  dev dependency pinned in the root `pyproject.toml` (S4b-1), gives them. PyObjC has no type
  stubs: `host.py` imports `Metal` under a typed wrapper with one `type: ignore` naming the
  reason.
- CP4 and CP6 pass on all three operating systems. If the `macos` runner's report is neither
  `apple-metal` nor `unavailable`, that is a finding recorded here before the assertion
  changes.

## 9. Delivery: the S4b PR series

| PR | Scope | IDs | Needs |
|---|---|---|---|
| S4b-1 | `capacity.py` (types, `Host`, recording and replay, the sampler; the selection's skeleton), `host.py`, `psutil` and `pyobjc-framework-Metal` in `node/pyproject.toml`, `types-psutil` in the root `pyproject.toml`, `uv.lock`, `tools/capture_probes.py` and its test, `test_capacity.py` (M14), `test_host.py` (CP4); ADR D7 and T14, SPEC §8.1, and REQ-16's and §7.4's Metal text under Q15 (a) (§7) | M14, CP4, CP5 | this TD merged |
| — | **The maintainer records** with the capture tool's fixed scripts (§2.7), on a GPU node, an Apple Silicon node and a CPU-only host, and hands over the sanitised files (Q13). No probe is needed to record | — | S4b-1 |
| S4b-2 | `nvidia.py`, `tests/fixtures/probes/nvidia.json`, `test_nvidia.py`; SPEC REQ-16's NVIDIA text (§7) | M1–M8 | S4b-1, the GPU recording |
| S4b-3 | `apple.py`, `apple.json`, `none.json`, `failure.json`, `test_apple.py`, the selection in `capacity.py`, `test_capacity.py`'s fixture and lint tests (M15, M16 over the four probe modules), `test_host.py`'s real-probe test (CP6); SPEC REQ-16's Apple and `none` text | M9–M13, M15, M16, K-CAP1, CP6 | S4b-1, S4b-2, the Apple and CPU-only recordings |
| S4b-4 | the wiring: `status.py`, `app.py`, `config.py` and `.env.example`, the harness, `test_status.py`, `test_http_status.py`, `test_config.py`, `test_process.py`, M16's scan extended to `config.py` in `test_capacity.py`; SPEC REQ-5, REQ-16, REQ-22, REQ-23, REQ-53; ADR T12; TD-slice-4a's ST4 (§7) | CP1–CP3 | S4b-2, S4b-3 |
| S4b-5 | the PPE (Q1): `compose.yaml`'s one variable, P12 in `test_sidecar.py`; SPEC §8.3, §9's rulings, §10's S4b-Q1; the ADR §10 row; `Enforced: yes`. Closes #38 | P12 | S4b-4 |

**Why this split.** mutmut mutates every changed Python file whole. `app.py` and `status.py`
change once, in S4b-4. The probes are new modules, mutated alone: S4b-2 and S4b-3 can be
reviewed in parallel once S4b-1 is in. `host.py` sits in S4b-1 with the capture tool that
uses it, so the tool can record before any probe logic exists: it runs a fixed raw-call
script per platform (§2.7), and replay serves a case's attempts as recorded (§2.1), so a
recording doesn't depend on the probe that will read it. What needs a probe moves with the
probes: CP6 (a real `auto` measurement) and M15 (every case replayed through its probe) in
S4b-3, which needs S4b-2 merged for `nvidia.json`'s cases; CP4 and CP5 test only the host and
the tool.

**No guard is needed.** No setting is accepted before the code that reads it (S4b-4), and
until S4b-4 status keeps S4a's staged report, which is still valid against the contract. No
PR reports a measured figure before the code that measures it is reviewed.

**The size gate.** Each PR stays within 15 files and 150 KB (`uv.lock` excluded). The largest
is S4b-4: `status.py`, `app.py`, `config.py`, `.env.example`, the harness, five test files
(`test_capacity.py` for M16's `config.py` part), `SPEC.md`, the ADR (T12), `TD-slice-4a.md`
and this TD make 14. S4b-1 makes 11 (`uv.lock` is excluded from both counts): `capacity.py`,
`host.py`, the two `pyproject.toml` files, the tool and its test, `test_capacity.py`,
`test_host.py`, `SPEC.md`, the ADR and this TD. S4b-3 is the one at risk on bytes: four
fixture files with two memory sizes per shape. If its fixtures pass 100 KB, `none.json` and
`failure.json` move to S4b-2, whose NVIDIA failures they mostly are.

## 10. Questions for the maintainer

Each has options and a recommendation (**R**). None is ruled. The Ruling column is filled in
as S4b-Rn when the maintainer rules on #38; SPEC §9's rows go in with S4b-5, as S4a's went in
with S4a-5.

| Q | Ruling | Question | Options | R |
|---|---|---|---|---|
| Q1 | — | **SPEC S4b-Q1.** What capacity does the PPE report from S4b? A probe fixture needs test mode, which the PPE no longer runs in (S4a-R16) | (a) the real probes: the PPE's nodes have no GPU, so each reports `source: none`; (b) a probe fixture, which needs test mode; (c) accept `SERIATIM_NODE_PROBE_FIXTURE` outside test mode in the PPE only | **a.** Pros: no test mode, so the PPE stays a node as S4a-R16 ruled; it runs the probe selection a CPU-only host really runs, and P12 checks a configured setting end to end. Cons: the PPE never shows a GPU's figures; they stay with the recorded fixtures (M1 to M13) and CP2. (b) gives a GPU-shaped report end to end, but undoes S4a-R16's "as a node": with the flag, a non-loopback listen address is refused whatever the keys (S2-R2), so `node-a` goes back to loopback behind a forwarder (`fwd-a`), and the hourly test-mode `WARNING` returns (keys and the exposure check stay). (c) gives a GPU-shaped report with keys and the real check, but a production sidecar could then report a capacity it never measured, which REQ-16's "none is ever estimated or invented" forbids. **Risk** of (a): a fault only a GPU-shaped report shows (in the gateway's `/seriatim/nodes`, S8) reaches no end-to-end test; S10's two-node PPE can revisit it |
| Q2 | — | Which probe runs on a host? REQ-16 names the probes and `none` but not how one is chosen | (a) by platform alone: macOS → Apple, elsewhere → NVIDIA if `nvidia-smi` is on PATH, else `none`; (b) as (a) by default (`auto`), plus a setting `SERIATIM_NODE_CAPACITY_PROBE` (`auto`, `nvidia-smi`, `apple-metal`, `none`) that pins one; a pinned probe that can't run is `unavailable` | **b.** With (a) alone, a GPU node whose service account's PATH lost `nvidia-smi` reports `none` ("no GPU"), which reads as a measurement and isn't one. Pinning lets S5's installer say "this is an NVIDIA node", so the same fault is `unavailable` with `nvidia-smi not found`. `auto` keeps REQ-44 (no hardware assumption in defaults). **Risk:** a setting more to get wrong; a wrong pin shows as `unavailable`, never as a figure |
| Q3 | — | REQ-16's "times out (2 s)": per command or for the whole measurement, and fixed or a setting? One NVIDIA measurement is up to 4 attempts of 3 `nvidia-smi` runs and an `/api/ps` read | (a) a fixed 2 s for the whole measurement, retries included; (b) 2 s per command, the whole bounded only by the attempts (up to 24 s and more); (c) a setting, `SERIATIM_NODE_CAPACITY_PROBE_TIMEOUT_S`, `0 < t ≤ 30`, bounding the whole measurement, default 2 s; (d) as (c), default 10 s, and each command also stopped at REQ-16's 2 s | **d.** Status waits for the probe, so only a whole-measurement bound keeps status's time bounded and known (§2.5). But the deadline can't cut inside an attempt and still report: an attempt cut short is incomplete (§2.2), and with no complete attempt the report is `capacity probe timed out`. At about 0.7 s per `nvidia-smi` run, as some Windows drivers take, one attempt needs over 2 s, so under (a) or (c)'s 2 s default such a node **never completes an attempt** and always reports `capacity probe timed out`. 10 s holds four such attempts (about 9 s), and the per-command 2 s keeps REQ-16's figure where it is meant, so one hung `nvidia-smi` is `nvidia-smi timed out` after 2 s, not a silent wait. A setting follows S4a-R4's precedent for Windows' slow probes. **Risk** of (d): on a slow node whose attempts keep disagreeing, or one whose probe stalls in a call no timeout reaches (Q6), status takes up to 10.5 s, at most once per 5 s cache (every report, a timeout included, is cached), and the gateway's status poll (S8) must allow it; a fast node is unaffected, since the deadline only bounds retries. (c) keeps status within 2.5 s but leaves a slow node `unavailable` until its operator raises the setting |
| Q4 | — | REQ-16's "the probe retries, up to 3 times": three attempts in all, or three retries after the first? | (a) three retries: at most 4 attempts, within the deadline; (b) three attempts in all | **a.** It is the plain reading of "retries … up to 3 times", and the deadline (Q3) bounds the cost either way. The SPEC text is made explicit in S4b-2 |
| Q5 | — | How is REQ-16's "measures again on each status request, caching for at most 5 s" built? | (a) on demand: a cache of at most 5 s from the end of the measurement, one measurement at a time shared by concurrent requests, failures cached too; (b) a background sampler every 5 s whatever the requests; (c) as (a), but a failure is not cached, so the next request measures again | **a.** It is REQ-16's rule, measures only when someone asks, and bounds `nvidia-smi` to one run per 5 s per node however hard status is polled. (b) runs the tools for ever on an idle node, and S4d's metrics can read the cache (`last()`) without it. (c) lets a failing node run its probe on every poll, which is when it is slowest |
| Q6 | — | How does the probe run without blocking the event loop? | (a) synchronous probe code in a daemon thread per measurement, with `host.run`'s bounded `Popen` (§2.4) and a synchronous `httpx.Client` of its own for `/api/ps`; (b) async probes: `anyio.run_process` and the status client | **a.** Asyncio's subprocess support depends on the loop: on Windows a selector loop has none, and the sidecar must not depend on which loop uvicorn picks. `psutil`, `sysctl` and Metal are blocking calls anyway. Synchronous probes are simple to replay and to mutate. Its own client keeps the probe off the status, health and ungated pools (TD-slice-4a §2.3's reasons). The daemon thread and its hand-back follow #159 and #164. **Risk:** a call that never returns (a Metal call, or an in-process read of a process in uninterruptible sleep) pins the measurement's thread for good; the sampler then answers `capacity probe timed out` at once, starts no other thread, and stays so until the sidecar restarts (§2.1). A child process no kill reaches is abandoned by `run` instead (§2.4), costing one stuck process and its reader thread, not the measurement. (b) has the same limits for Metal and `psutil`, which have no async form |
| Q7 | — | Does the NVIDIA probe read `/api/ps` itself, or reuse the read status already makes? | (a) its own read, at step 3 of each attempt; (b) status's read, passed in | **a.** REQ-16 orders the steps (A, processes, `/api/ps`, B) so the consistency check brackets `/api/ps`; status's read happens at another moment, and the sampler's cached report would otherwise mix two moments. The cost is one more loopback read per measurement, at most one per 5 s |
| Q8 | — | Which service managers does S4b's process-tree lookup support? REQ-16 names three, but only the NVIDIA probe reads the tree, and NVIDIA nodes are Windows or Linux | (a) the Service Control Manager and systemd; launchd not built; `SERIATIM_NODE_OLLAMA_SERVICE` keeps REQ-16's macOS default `org.seriatim.ollama`, read by no probe, only by REQ-53's check; (b) all three, as REQ-16 lists | **a.** No supported Mac has an NVIDIA GPU, and the Apple probe never attributes (REQ-16, "The limitation"), so launchd code would have no caller and no test that means anything. **Consequence for the default:** revision 1 set the macOS default to `ollama.service` and proposed dropping the macOS default from REQ-16. S6 installs the launchd label `org.seriatim.ollama` (SPEC §7.4), and REQ-53's local-only check compares the sidecar's `ollama_service` with the installed service's name, so that default would fail the check on every Mac. Under either option the macOS default is `org.seriatim.ollama` (§2.6, §6). **Risk:** a Linux NVIDIA node is supported by the probe but has no install script (S5 is Windows, S6 macOS); its systemd lookup is tested by fixtures and CP1, CP4 only; a setting on macOS that no probe reads can drift unnoticed until S6's check |
| Q9 | — | Where does S4b's code live? | (a) four new modules: `capacity.py` (interface, sampler), `nvidia.py`, `apple.py`, `host.py` (all OS calls); (b) one `capacity.py`; (c) a `seriatim_node/capacity/` package | **a.** The probes stay pure and fast to mutate, and every OS call sits in one small module whose unkillable survivors are easy to list. (b) makes one large module mutmut rescores whole on every change. (c) works, but `[tool.mutmut]`'s `only_mutate = ["seriatim_node/*"]` and the import layout assume flat modules |
| Q10 | — | When is `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` checked? REQ-16 calls bad forms "configuration errors", but an entry that matches nothing can only be found by the probe | (a) its form at load (exit 2, REQ-23's rule), and what needs the hardware (an unmatched entry, a `MIG-` entry) at probe time (`unavailable`); (b) everything at probe time: never an exit, always `unavailable` with an error | **a.** REQ-23 stops startup on a value out of range, and a mistyped setting is caught at install, when S5's installer starts the sidecar. **Risk:** an information-only setting can then stop the gate from starting; (b) avoids that, at the cost of a fault that only shows as `unavailable` in `/seriatim/nodes` |
| Q11 | — | Indices in `CUDA_VISIBLE_DEVICES` are accepted "only if the Ollama service also sets `CUDA_DEVICE_ORDER=PCI_BUS_ID`" (REQ-16), but the sidecar can't read the service's environment, and the ADR row wants tests "with and without `PCI_BUS_ID`" | (a) a sidecar copy, `SERIATIM_NODE_CUDA_DEVICE_ORDER`, like the other copies, checked against the service by REQ-53; indices without `PCI_BUS_ID` in it → exit 2; (b) no copy: indices are always mapped by bus id, and only REQ-53 checks the service | **a.** The rule becomes something the sidecar enforces and CP1 tests, and REQ-53 already compares copies of the service's settings. (b) relies on S5's check alone, and its "without `PCI_BUS_ID`" case has nothing to test in S4b |
| Q12 | — | Two NVIDIA parsing details REQ-16 leaves open: where the bus id comes from, and what bracketed values other than `[N/A]` mean | (a) `pci.bus_id` appended to both inventory queries; any bracketed `used_memory` (`[N/A]`, `[Insufficient Permissions]`, `[Not Supported]`) is unknown, and any bracketed inventory memory field is malformed; (b) a separate bus-id query, only when indices are used; only `[N/A]` is unknown, other bracketed values are malformed | **a.** One query keeps the bus ids in the same sample as the inventory, with no fourth command to time out. Every bracketed value says "no figure", so treating them alike keeps attribution's fallback, rather than discarding the sample on a driver's wording |
| Q13 | — | Where do the fixtures come from? SPEC §8.1: "recorded from real tools, then sanitised", but no node can produce some shapes (two devices, MIG, a transition, a failure, a second memory size) | (a) recorded with `tools/capture_probes.py` on real nodes for every shape the fleet has; the others **derived** from a recording by a stated edit, each case naming its source and its edit (M15); (b) everything hand-written; (c) wait for hardware that shows every shape | **a.** Real output where it exists (formats, spacing, Windows paths, real figures), and honest provenance where it can't. (b) loses the real formats §8.1 asks for; (c) blocks S4b indefinitely. **Cost:** a recording step by the maintainer between S4b-1 and S4b-2 (§9), with the tool's fixed scripts, which need no probe (§2.7) |
| Q14 | — | SPEC §8.1 asks for "one directory per shape" under `tests/fixtures/probes/`; about 30 cases as files would exceed the 15-file gate on their own | (a) one JSON file per group (`nvidia.json`, `apple.json`, `none.json`, `failure.json`), each a map of named cases (Appendix A); (b) a file per case, in directories, shipped in PRs of their own | **a.** The groups are §8.1's directories, the cases its shapes, and each probe PR stays within the gate. (b) adds fixture-only PRs a reviewer can't check against the code that reads them |
| Q15 | — | How are the two new dependencies added? REQ-16 names `psutil`; SPEC §7.4 has `pyobjc-framework-Metal` as an optional `macos` extra the installer adds | (a) `psutil` pinned and hash-locked for every platform; `pyobjc-framework-Metal` as a dependency with the marker `sys_platform == 'darwin'`, so every macOS install has it; it brings `pyobjc-core` and `pyobjc-framework-Cocoa`, locked the same way; (b) `psutil` as (a), Metal as the `macos` extra, per §7.4; (c) no `psutil`: our own process-tree code per OS. Under each, `types-psutil` (or nothing, under (c)) joins the root's `dev` group, since `psutil` ships no types and `mypy --strict` needs them | **a.** An extra the installer forgets degrades every Mac to "Metal can't be read" (`wired_limit` or `unavailable`) without an error, and CI's `macos` leg would only test the real Metal path if it remembered the extra too. The marker keeps it off Linux and Windows. (c) is `psutil`'s code, ours to maintain, with Windows branches ubuntu's mutation run can't kill (S4a-R1's reasoning). **Docs with the code:** under (a) Metal is a dependency from S4b-1's lock, so SPEC REQ-16's "optional … dependency, which the macOS install script adds" and §7.4's "installs the `macos` extra" change in S4b-1 (§7), not later. **Risk:** PyObjC adds three macOS-only wheels with native code to the lock, and `psutil` one on every platform (T14); Dependabot covers them |
| Q16 | — | Is `capacity` redacted for `infer` keys? REQ-5 redacts holders and the admin reason, and says nothing of capacity; a device's `uuid` and `name` identify hardware, and its `used_bytes` shows memory every program uses | (a) no: the whole report for every key; (b) `uuid` and `name` null for `infer` keys, which needs a contract change (both are non-null strings today) | **a.** The report is information for operators, the gateway reads it with the node's admin key anyway (REQ-5), and a GPU's model name and UUID give an `infer` holder nothing to act on. No contract change. **Cons and risk:** an `infer` key sees each GPU's UUID (a stable hardware identifier) and, per device, `used_bytes` and `free_bytes`, which include memory other programs on the node use: by polling status, a key holder can watch other programs' GPU use over time. T12's residual risk says so (§7, S4b-4). (b) hides the identifiers but not the used memory; hiding that too would leave `infer` keys only the node's `usable_bytes`. (b) can follow without breaking clients, since the fields stay present |
| Q17 | — | How does the sidecar log capacity, and how does it read `sysctl`? | Logging: (a) an `event: capacity` line on change only, `WARNING` for `unavailable` or a transition, plus a once-per-PID line for an unexpected name in the tree; (b) a line per measurement at `DEBUG`; (c) none. `sysctl`: (a) `sysctlbyname` through `ctypes`, an unknown OID as `ENOENT`; (b) the `sysctl -n` command, an unknown OID from its error text | **a, a.** On change only, a healthy node writes one line, as S4a-R10 did for the exposure check, and a failing one says so once per change rather than every 5 s of polling. REQ-16 requires the name line. `ctypes` gives the errno, where `sysctl`'s error text varies by macOS version, and spawns no process for the four reads each measurement makes |
| Q18 | — | REQ-16 counts a failed cross-check (`size_vram` with no tree memory; `ollama_used` above `used`) as a transition, but the contract's `transition` means "inventories disagreed on every retry". What is reported when the check fails on every attempt while the inventories agree? | (a) the last attempt with attribution unavailable (the fallback: `free_plus_ps` on one device, `free_only` on several), the warning `attribution cross-check failed`, `transition` unset; (b) the transition rule: `min`/`max`, `free_only`, `transition: true`; (c) `unavailable` | **a.** The inventories agree, so their figures are sound; only attribution is in doubt, and the fallback is REQ-16's own answer to doubtful attribution. (b) misreports a stable sample as a transition; (c) throws a sound measurement away |
| Q19 | — | REQ-16 says what is reported when the figures differ on every attempt, or a check fails on every attempt, but not when no attempt agreed and the outcomes are mixed: figures differ on some attempts and a check fails on others, or figures differ and then the device lists differ on the last | (a) the last complete attempt decides: its outcome picks the rule (lists differ → `inventory changed`; figures differ → the transition rule; check failed → Q18's fallback), from that attempt's figures; (b) the worst outcome over all complete attempts decides, in the order lists differ, figures differ, check failed, with the last attempt's figures; (c) any mixture is `unavailable`, `inventory changed` | **a.** The last attempt is the newest view of the device, and the reported figures already come from it (inventory B); it needs no memory of earlier attempts, and each mixture has one defined answer (§2.2, M7). (b) lets one early hot-plug blip turn a later stable sample into `inventory changed`. (c) throws away a measurement every time the load shifts during a retry. **Risk:** with (a), lists that differ only on the last attempt give `inventory changed` even if the three before only had figures differing; the next measurement, 5 s later, retries |

## Appendix A — Data shapes

A fixture file (`nvidia.json`, shortened): one case, its recording and its hand-written
expectation.

```json
{"schema": 1,
 "cases": {
  "one-device-tree-using-memory-24g": {
   "derived": null,
   "attempts_used": 1,
   "recorded": {
    "platform": "win32",
    "settings": {"cuda_visible_devices": null, "cuda_device_order": null,
                 "ollama_service": "ollama-service"},
    "once": {
     "which": {"nvidia-smi": "C:\\placeholder\\nvidia-smi.exe"},
     "service_tree": {"pids": [101, 102], "names": {"101": "ollama.exe", "102": "ollama.exe"},
                      "error": null}},
    "attempts": [
     {"inventory_a": {"exit_code": 0, "overflow": false,
                      "stdout": "0, GPU-00000000-0000-0000-0000-000000000000, gpu-0, 24576, 9000, 15576, 00000000:00:00.0\n"},
      "apps": {"exit_code": 0, "overflow": false,
               "stdout": "GPU-00000000-0000-0000-0000-000000000000, 102, C:\\placeholder\\ollama.exe, 8200\n"},
      "api_ps": {"models": [{"name": "model-0", "size": 9000000000, "size_vram": 8598323200}],
                 "error": null},
      "inventory_b": {"exit_code": 0, "overflow": false,
                      "stdout": "0, GPU-00000000-0000-0000-0000-000000000000, gpu-0, 24576, 9010, 15566, 00000000:00:00.0\n"}}]}},
   "expected": {
    "source": "nvidia-smi", "usable_bytes": 24920457216, "basis": "free_plus_ollama",
    "devices": [{"index": 0, "uuid": "GPU-00000000-0000-0000-0000-000000000000", "name": "gpu-0",
                 "total_bytes": 25769803776, "used_bytes": 9447669760, "free_bytes": 16322134016,
                 "ollama_used_bytes": 8598323200, "usable_bytes": 24920457216,
                 "basis": "free_plus_ollama"}]}}}}
```

(The figures above illustrate the layout only; the real cases come from recordings, Q13. The
`expected` of a real case is checked by hand against its raw figures, as §8.1 asks. The keys
are §2.1's kinds: `once` holds `which`, `service_tree`, `sysctl` (keyed by OID name) and
`metal`; each attempt holds `inventory_a`, `apps`, `api_ps` and `inventory_b`. A raw
recording holds `--attempts` attempts; this case's first agrees, so `attempts_used` is 1. An
Apple case has `once` only: `metal` (`{"has_unified_memory": true,
"recommended_max_working_set": …}` or null) and `sysctl` (`{"hw.memsize": 137438953472,
"iogpu.wired_limit_mb": {"missing": true}, …}`, a failed read as `{"failed": true}`), and an
empty `attempts`.)

A status document's `capacity` on an Apple Silicon node with a raised wired limit:

```json
{"source": "apple-metal", "usable_bytes": 103079215104, "basis": "wired_limit",
 "devices": [], "total_bytes": 137438953472, "wired_limit_mb": 98304,
 "memory_pressure": "normal", "default_num_ctx": 8192, "kv_cache_type": "q8_0",
 "flash_attention": true, "measured_at": "2026-12-07T10:00:00.123Z"}
```

On a CPU-only host (the PPE, P12):

```json
{"source": "none", "usable_bytes": null, "basis": null, "devices": [],
 "default_num_ctx": 2048, "kv_cache_type": null, "flash_attention": null,
 "measured_at": "2026-12-07T10:00:00.123Z"}
```

A failure:

```json
{"source": "unavailable", "usable_bytes": null, "basis": null, "devices": [],
 "default_num_ctx": null, "kv_cache_type": null, "flash_attention": null,
 "measured_at": "2026-12-07T10:00:00.123Z", "error": "inventory changed"}
```

A `capacity` line:

```json
{"ts":"2026-12-07T10:00:00.456Z","level":"WARNING","event":"capacity","source":"unavailable",
 "basis":null,"error":"nvidia-smi timed out","warnings":[],"usable_bytes":null,"node":"node-a"}
```

## Appendix B — What S4b changes in S1's to S4a's tests

- **ST4** (TD-slice-4a) asserts the staged `capacity` (`capacity probe not built`). From
  S4b-4 that half is gone: `build_status` takes a measured report, and CP2 checks it through
  the route. ST4 keeps the staged `admin_state` until S4c, and keeps validating every status
  document against `NodeStatus`, now with a replayed `none` report in place of the staged
  one. TD-slice-4a's ST4 row and §2.2 say so (S4b-4); ST4 keeps its ID, so no
  `TD-ID-REMOVED` waiver is needed.
- **ST1 to ST3 and ST5** call `build_status` with a `capacity` argument (a fixed `none`
  report); what each checks is unchanged.
- **The harness.** `start_sidecar(…, capacity=…)` takes a factory, by default a sampler over
  `ReplayHost` with `none.json`'s case, so no component test runs a real probe.
  `process_env` names that case's recording in `SERIATIM_NODE_PROBE_FIXTURE`, written to the
  log directory as the exposure fixture is, so R1 to R9 and A4 never run `nvidia-smi` on a
  developer's GPU host (CP3).
- **C1** (`test_config.py`) compares `model_dump()` exactly, so its dict gains the S4b
  settings' defaults (S4b-4).
- **K-OAS1** is unchanged: no route is added.
- **P10** validates status against `NodeStatus` already; from S4b-4, when the staged report
  goes, its document has `source: none`, which the contract allows. P12 checks the capacity itself.
