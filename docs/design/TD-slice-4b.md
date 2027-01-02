# TD — Slice 4b: capacity reporting

**Status:** ruled; Revision 5. **Date:** 2026-12-08. The design for ADR-001 §10's S4b row
(issue #38, part of #30). Every question of §10 is ruled, each with its recommendation: the
maintainer ruled Q13 (a) and Q16 (a) himself, and the review proxy decided the other 19 in
its comment on #38 (7492508863), about PR #170, which he left standing. The rulings are recorded as S4b-R1 to S4b-R21: S4b-Rn rules
Qn (§10). Q1 is SPEC §10's open question S4b-Q1, so S4b-R1 rules it (a).

Enforced: yes

(The `td-test-ids` check, SPEC REQ-63, reads this line. S4b's code ships as the PRs in §9.
Each PR marks the tests of the IDs its §9 row gives it with `@pytest.mark.td("<ID>")`. The
**last** one, S4b-5, sets this line to `yes`, so from then on every ID of §8 must have a
passing test: M1 to M17, K-CAP1 and CP1 to CP9 run in `test-linux` and `test`, P12 in the `ppe`
job; IDs are discharged from the `test-linux` and `ppe` reports only.)

**Revision 5** applies two changes the maintainer asked for after #170 merged. **Flexibility:**
machines and GPUs are swapped in and out at will, so nothing names a machine, a GPU model, a
vendor or a device count outside the probe adapters, and recording is a standing step, not
one made once on two named machines: whenever a node's hardware is added, removed or
changed, the same line is run there, and the dev session updates the fixtures and says
what shape the node now has (§2.7, "When hardware changes"; §9, Q13).
**Hand-over:** the recordings go to the dev session privately, never attached to a public
thread, so nothing is published before the dev session has checked and read it; a form
every check misses is still a residual risk once committed (§2.7).
- **S4b-1 in three** (§9): its measured diff was about 270 KB, so S4b-1a carries the
  dependencies, `probe_raw.py` and `capacity.py` (M14, M17), S4b-1b `host.py` (CP4, CP7,
  CP8), and S4b-1c the capture tool (CP5). S4b-1b first held both; its review's fixes took
  it to 159 KB.
- **S4b-1a's details** (what the code fixed): `COMMAND_TIMEOUT_S`, `KILL_WAIT_S` and
  `GRACE_S` live in `capacity.py`; the selection's skeleton takes the two probes as
  arguments, and the replay API is spelled out (§2.1); the report's key order, the `ERROR`
  line and the name line's field (§2.1, §2.8); a result that reaches the loop after its
  give-up instant is dropped even when no waiter recorded the timeout, and a thread that
  ends after its loop closed still clears its held mark (§2.1); rows split on `\n` alone
  and decimal fields are bounded (§2.2).
- **S4b-1b's and S4b-1c's details:** `find_ollama_service` on Windows matches a service whose own PID is
  an Ollama process as well as one whose PID is an ancestor of one, and skips a service
  whose PID can't be read (§2.4, CP7), as the review of revision 4 asked; a host without
  `systemctl`, and a cgroup that can't be read (§2.4); the check's rule for PIDs and bus
  ids, bracketed `used_memory`, the tool's exits and the summary's wording (§2.7); Metal
  imported by name, with no `type: ignore` (§8.1); CP5's file is
  `tests/node/test_seriatim_capture.py`, since `tests/tools/test_capture.py` already holds
  that basename and pytest's default import mode refuses two test modules of one name.
- **S4b-1r's details:** the scripts pin uv 0.11.19 with the four SHA-256s of §2.7's table,
  and their small rules (§2.7, the paragraph after the script's step 5). CP9's lock refusal drops a dependency from the
  copy's `node/pyproject.toml`, which uv tells from its cache under `UV_OFFLINE=1` (a changed
  pin would need the index instead); a `curl` that leaves a marker is first on the `.sh` runs'
  `PATH`, so a fetch would show; on `windows` the fake uv can't leave a marker (it is no
  executable), so there the script's sentence being its only output is the check; "its
  temporary directory is gone" is checked as no `record-capacity.*` left in the run's
  `TMPDIR` (`TEMP`); `shellcheck` is required on Linux in CI (the `CI` variable set) and
  skipped elsewhere when missing.

- **S4b-2a's details** (S4b-2a-1 and S4b-2a-2). What the code fixed: `probe` takes
  `nvidia-smi`'s path, as `NvidiaProbe` passes it, with `settings` and `clock` bound by
  keyword (§2.2). Four gaps the TD left, each filled as below, **proposed in S4b-2a-1, for
  the maintainer's confirmation**:
  1. **The cut** (built in S4b-2a-2): a step starts only while time is left (the clock
     before the deadline); at or past it the attempt is cut. A run that timed out
     (`exit_code` null, not refused, no overflow) was cut when its timeout was the time
     left (under 2 s), with no clock read, since a host can't time a command out before its
     timeout. The tree's or `api_ps`'s error was a cut when its timeout was the time left
     and the monotonic clock, read when it returns, is at or past the deadline less
     `CUT_SLACK_S` (0.05 s), since Python's `time.monotonic` on Windows ticks every ~15.6 ms
     and can read one tick short (§2.1). *Proposed in S4b-2a-1, for the maintainer's
     confirmation.*
  2. **The warnings' order:** the tree's, then each device's `free_only` warning in index
     order, then `attribution cross-check failed`. *Proposed in S4b-2a-1, for the
     maintainer's confirmation.*
  3. **A transition report** (built in S4b-2a-2) keeps the tree's warnings, since a readable
     tree's warnings always go into the report (§2.2, step 3), and carries no other: no
     device's `free_only` warning, as every device is `free_only` by the transition rule. The
     cgroup v1 warning is therefore not dropped on a transition. Neither a transition report
     nor Q18's fallback carries `unexpected_names`, since nothing of a process row is
     credited there (Q20). *Proposed in S4b-2a-1, for the maintainer's confirmation.*
  4. **The fixture's provenance and sizes:** a case's `derived` is `{"from": <recording
     file name>, "edit": <the edit>}`, or null for a case as recorded, and a shape with a
     memory figure is two cases named `<shape>-<n>g`, `<n>` the size in GB of its first
     device (Appendix A, Q13). *Proposed in S4b-2a-1, for the maintainer's confirmation.*

- **S4b-2b's details.** What the code fixed: a failed process query and a tree with an
  error each give the fallback, a cross-check that fails makes the attempt a failed check,
  and `NvidiaSettings` carries `visible`, `probe_raw.parse_visible`'s result, `all` by
  default (§2.2); indices need known, distinct bus ids (§2.2, "Which devices"; §4). Six gaps the TD left, each filled as below, **proposed in S4b-2b, for
  the maintainer's confirmation**:
  1. **A bracketed `process_name`** (Q20's note): a tree row whose `process_name` is
     wholly bracketed, one `[...]` and nothing else (`[Insufficient Permissions]`,
     `[N/A]`), is unknown, not unexpected: its memory is credited by the tree's rule as any
     row's, and nothing goes into `Measured.unexpected_names`. A name only partly
     bracketed (`[x]\proc-0`, `[a] x [b]`) is compared as any other. `probe_raw`'s
     bracketed `used_memory` keeps its wider form (`[` to `]`, Q12): there any such value
     only means "no figure", which moves a device to the fallback and never credits memory.
     `capture.py` is unchanged, so its sanitiser still maps such a name to `proc-<n>`, and
     M2 tests the rule with rows written in the test (§2.2, "Whose memory"). *Decided by
     S4b-2b; proposed, for the maintainer's confirmation.*
  2. **`CUDA_VISIBLE_DEVICES` per inventory:** the visible set is chosen in each
     inventory, A and B, unfiltered (by UUID, or by index in that inventory's bus-id
     order); the process rows are read only through a visible device's UUID, so a hidden
     device's rows count nowhere. An entry that matches nothing in either is
     `CUDA_VISIBLE_DEVICES entry matches no device` at once, as any fatal step: for
     inventory A, right after A, before the process query runs (§2.2, "The order"); indices
     that map to other devices in B than in A make the lists differ (a retry). **Note the
     case this decides:** a device named by the setting (by UUID or index) that drops off
     the bus between A and B is fatal (`entry matches no device`), not "lists differ"
     with its retries; the alternative is to treat an entry unmatched in B as lists
     differing. With indices, an inventory whose `pci.bus_id` values are empty, bracketed
     or repeated (compared case-insensitively) is fatal too, `pci.bus_id unknown or
     repeated: CUDA_VISIBLE_DEVICES indices cannot be mapped`, since no order can be
     known; UUIDs and an unset value need no bus id (PR review D1). *Proposed in S4b-2b,
     for the maintainer's confirmation.*
  3. **Nothing run for a `MIG-` entry:** like an empty value or `-1`, a `MIG-` entry is
     answered before any `nvidia-smi` run (`attempts_used` 0), since no inventory can make
     it supported. *Proposed in S4b-2b, for the maintainer's confirmation.*
  4. **The tree's error in the report:** `attribution unavailable: <tree error>` is one of
     the tree's warnings, before its own (the cgroup v1 warning), so gap 2's order holds
     and a transition report keeps it as it keeps the tree's other warnings (gap 3).
     *Proposed in S4b-2b, for the maintainer's confirmation.*
  5. **A failed process query on several devices:** every visible device is `free_only`
     with its own warning, as for `[N/A]` rows (§2.2, "Usable memory"). On one device it
     is `free_plus_ps` with **no** warning, unlike a tree error, which carries one: this
     asymmetry is deliberate, since SPEC REQ-16 sends a failed query to the WDDM rule
     ("attribution is unavailable, and the WDDM rule below applies"), whose `free_plus_ps`
     carries no warning, and §4 names a warning for the tree's errors only. A warning for
     a failed query (say `attribution unavailable: the process query failed`) is open to
     the maintainer. *Proposed in S4b-2b, for the maintainer's confirmation.*
  6. **A row forged by a `\n` in a process path** (§2.2, "The commands"): accepted as a
     residual risk, within these bounds: a forged row counts only for a PID in Ollama's
     tree and a UUID in the inventory; the check `ollama_used ≤ min(used_A, used_B)`
     limits what it can credit, a breach being retried and, on the last attempt, the
     fallback; and usable memory is capped at the device's total. *Proposed in S4b-2b, for
     the maintainer's confirmation.*

- **S4b-3's details.** What the code fixed: `apple.probe` follows §2.3's rules in order,
  reading Metal, then `hw.optional.arm64` (unless Metal says no unified memory), and nothing
  after a rule that ends the probe; `select` takes `nvidia.probe` and `apple.probe` as passed in (each imports
  `capacity`, so `capacity` can't import them); the recordings are a darwin one (Metal
  readable, wired limit 0, pressure 1) and a `none` one from a Linux host with no
  `nvidia-smi` (`once` holding only `which`). Gaps the TD left, each filled as below,
  **proposed in S4b-3, for the maintainer's confirmation**:
  1. **`capacity.measurement`**, the sampler's `measure`: `measurement(new_host, choice, *,
     nvidia, apple)` gives a function of the deadline that takes `new_host()` (the one
     `RealHost`, whose abandoned child must outlive a measurement, or a new `ReplayHost`,
     which serves one measurement from the start), the probe `select` reads from it, and
     runs it. S4b-4's lifespan builds the sampler on it; CP6, M12 and M13 use it now.
     *Proposed in S4b-3, for the maintainer's confirmation.*
  2. **Figures no Mac gives** (only an edited recording can): a `hw.memsize` of 0 or less is
     `hw.memsize unreadable`, as a missing OID is; a negative `iogpu.wired_limit_mb` reads as
     a failed read (`wired_limit_mb: null`); a negative `recommendedMaxWorkingSetSize` makes
     Metal count as unreadable (so `hw.optional.arm64` decides unified memory, and no budget
     is negative), while 0 is a budget of 0. So every Apple report validates against
     `Capacity`'s minimums (K-CAP1). *Proposed in S4b-3, for the maintainer's
     confirmation.*
  3. **`hw.optional.arm64`:** only 1 is unified memory; any other integer (0, 2, a negative)
     is `none`, as §2.3's "`== 1`" reads. A missing pressure OID is `pressure level
     unreadable`, as a failed read is. *Proposed in S4b-3, for the maintainer's
     confirmation.*
  4. **The Apple probe's deadline** is taken, as `Probe` has it, and unused: none of its
     reads can be bounded (Q6's risk), and it sets no `at`, so `measured_at` is the end of
     the measurement (§2.1). *Proposed in S4b-3, for the maintainer's confirmation.*
  5. **The Apple and `none` fixtures:** a case's size suffix is `hw.memsize` in GiB
     (`-128g`, and `-96g` derived with `hw.memsize` and Metal's working set at 3/4); M15
     checks that every suffix is the first device's total, or the Apple total, in GiB. Their
     cases have `attempts_used` 0 and `trimmed: false` (nothing is dropped), and each
     recording is committed once as recorded: the darwin one as `metal-wired-unset-128g`
     (`derived` null), and the Linux one as `no-nvidia-smi-linux`, whose `derived` note
     (edit `none: …`) says its file name was given to the tool on the command line, its
     process-id part chosen, since the recording script, which names the file, can't run
     from a directory the dev session may write to. *Proposed in S4b-3, for the maintainer's
     confirmation.*
  6. **Which probe a case is replayed with:** a case holds no choice. M15 replays every case
     with `auto`, except a `darwin` recording with `nvidia-smi` found (M6's
     `service-lookup-not-supported`, an NVIDIA probe pinned on macOS), replayed with
     `nvidia-smi` pinned. M12 replays committed cases under each pinned choice in the test;
     for the Apple probe pinned on Linux, `none.json`'s `apple-reads-failing-linux` adds the
     Apple reads as `RealHost` answers them off macOS (Metal null, each `sysctl` failed),
     which `auto` never asks for. *Proposed in S4b-3, for the maintainer's confirmation.*
  7. **`failure.json`'s cases** are named apart from `nvidia_a2.json`'s
     (`inventory-times-out` is M7's there), so M13's timeout is inventory B's; it adds exit
     127 (a command gone since `which`, §2.4) and the refusal, and its overflow exits 1, as
     the job object kills on Windows. *Proposed in S4b-3, for the maintainer's
     confirmation.*
  8. **K-CAP1's M part** is checked on the report of every committed fixture case, replayed
     through the selection with the context settings set; a test's own edit of a case is
     compared with a case's `expected` or with fixed figures, not checked again. *Proposed
     in S4b-3, for the maintainer's confirmation.*
  9. **M16's scan** flags a number of absolute value 1 MiB or more, an integer or a float,
     and exempts only `capacity.py`'s own `MIB = <literal>`. *Proposed in S4b-3, for the
     maintainer's confirmation.*
  10. **CP6** points the real host's `/api/ps` at a loopback port where nothing listens, so
      no test reads a real Ollama. Off macOS it asserts `none` where `nvidia-smi` is not on
      `PATH` (every CI runner), and `nvidia-smi` or `unavailable` on a development host that
      has it; on macOS, `apple-metal` or `unavailable` where `platform.machine()` is
      `arm64`, and `none` too elsewhere (an Intel Mac). The report goes into the JUnit file
      as the test's `capacity` user property, as `conftest.py` writes `td`
      (`record_property` warns under `xunit2`). *Proposed in S4b-3, for the maintainer's
      confirmation.*
  11. **SPEC REQ-16's selection text** names `SERIATIM_NODE_CAPACITY_PROBE` now, with the
      note that it is read from S4b-4, since §7 gives S4b-3 the selection's text and S4b-4
      the setting (REQ-23). *Proposed in S4b-3, for the maintainer's confirmation.*
  12. **Apple Silicon needs `hw.optional.arm64 == 1` in every case** (a change to §2.3's
      rule 1, from PR review D2): Metal's `has_unified_memory` alone made an Intel Mac,
      whose integrated GPU Metal reports as unified, `apple-metal`, where REQ-16 says Intel
      graphics give `none`. Metal is read first; a `has_unified_memory` of false is `none` at
      once, and otherwise `hw.optional.arm64` is read whether Metal was readable or not: 1
      goes on, a missing OID or any other value is `none`, and a failed read is
      `unavailable` (`hw.optional.arm64 unreadable`), now with Metal readable too. M10 adds
      `intel-mac-arm64-missing`, `intel-mac-arm64-zero` and `metal-arm64-unreadable`.
      *Proposed in S4b-3, for the maintainer's confirmation.*
  13. **Metal's budget is capped at the total**, as the wired limit is:
      `min(recommended_max_working_set, total_bytes)`, so an Apple report's `usable_bytes`
      is never above its `total_bytes`, which K-CAP1 now checks (PR review m2). *Proposed
      in S4b-3, for the maintainer's confirmation.*

**Revision 4** applies the rulings S4b-R1 to S4b-R21: §10's Ruling column is filled, and
text only an unchosen option needed is gone (§1, §2.2, §2.6, §2.7, §6, §7, §9, Appendix A).
ADR T12's edit records Q16 (a) as a risk the maintainer accepted (§7). Q13 (a) came with a
condition, that a recording costs the maintainer one command per machine and nothing else,
so the capture tool moves into the node package as `seriatim_node/capture.py`, with the
console script `seriatim-capture`; a recording script per platform (S4b-1r) fetches a pinned
uv and runs the tool from an archive of a fixed commit, so the maintainer pastes one line per
machine and nothing else; the tool finds the Ollama service itself; the files reach the
repository through #38, committed by the dev session (§1, §2.7, §8 CP9, §9, Q13); revision 5
replaces #38 with a private hand-over.
- **Revision 4, review fixes** (the proxy's send-back of `1f17c70`): the commit hash is an
  argument of the pasted line, not written into the script; the script runs nothing unpinned
  (a uv binary checked against its SHA-256, the dependencies from `uv.lock` with hashes, no
  build backend) and §7's T14 edit says what runs on the maintainer's machine; the sanitising
  check is a function, `capture.check_sanitised`, that the tool runs on its own output before
  writing, and M15, CP9 and the dev session call; CP9 per OS, offline, from the checkout, with
  a path-filtered workflow for the archive URL and the real uv download; the service lookup is
  a `Host` method, `find_ollama_service`, matching a service by the Ollama process in its
  tree, tested in CP5 and CP7; Appendix A's Apple sentence restored; §8.1, §9, §10 and Q13
  updated for S4b-1r and CP9.

**Revision 3** answered the review of revision 2 on #170 and the scenario pass #171, as
review fixes: the module `probe_raw.py` for the raw calls, in S4b-1, with M17; the tree read
in each attempt; the attribution checks only where attribution is available; the real tree
and `/api/ps` tested (CP7, CP8) and `run`'s refusal (CP4); the timing of `KILL_WAIT_S` and
`GRACE_S`; the sanitiser keeping only Ollama's executable names; M16's and P12's scope; the
SPEC changes completed; new Q20 and Q21; #171's 27 scenarios mapped (Appendix C). Its
second and third review rounds bounded the `/api/ps` helper, kept malformed rows out of the
committed fixtures, and gave §9's split of S4b-2 with its fallback.

**Revision 2** answered the pre-review of revision 1: the capture tool's fixed raw-call
script and replay by recorded attempts; hidden GPUs; the deadline (Q3, Q19); `host.run`'s
bounded reads and kills; sanitisation; `which`; `ollama_service`; M16; the ADR's T12 and T14
rows; the dependencies (Q15).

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
  (REQ-67; S4d). S4d reads the sampler of §2.1 (`get()` or `last()`, Q5) and needs nothing
  else from S4b;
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
| 1a | `node/seriatim_node/probe_raw.py` (new) | the raw calls: the NVIDIA query argv and their row parsers, the `CUDA_VISIBLE_DEVICES` grammar, Ollama's executable names, the per-platform service default; standard library only (§2.2, §2.6) |
| 2 | `node/seriatim_node/nvidia.py` (new) | the NVIDIA probe: attribution, the fallbacks, the consistency check, the `CUDA_VISIBLE_DEVICES` filter (§2.2) |
| 3 | `node/seriatim_node/apple.py` (new) | the Apple Silicon probe: unified memory, the budget, pressure (§2.3) |
| 4 | `node/seriatim_node/host.py` (new) | the real host: commands, the service's process tree, the capture tool's service lookup, `sysctl`, Metal, `/api/ps` (§2.4) |
| 5 | `node/seriatim_node/status.py` | `build_status` takes the measured `capacity`; the staged report goes (§2.5) |
| 6 | `node/seriatim_node/app.py` | the sampler in the lifespan; status reads it beside Ollama (§2.5) |
| 7 | `node/seriatim_node/config.py` | the S4b settings and their load step (§2.6) |
| 8 | `node/pyproject.toml`, `pyproject.toml` and `uv.lock` | `psutil`, and `pyobjc-framework-Metal` on macOS, which brings `pyobjc-core` and `pyobjc-framework-Cocoa` into the lock (Q15); `types-psutil` in the root's `dev` group, for `mypy --strict` |
| 9 | `node/seriatim_node/capture.py` (new), its console script `seriatim-capture` in `node/pyproject.toml`'s `[project.scripts]`, `tests/node/test_seriatim_capture.py` (new); `tools/record_capacity.sh` and `tools/record_capacity.ps1` (new), `tests/tools/test_record_capacity.py` (new) | records a node's raw calls by a fixed script, sanitises them and checks the result (`check_sanitised`) before writing; the two scripts fetch a pinned uv and run the tool from the commit's archive with `uv.lock`'s hashes, one pasted line per machine (§2.7, S4b-1r) |
| 9a | `.github/workflows/security.yml` | `pip-audit` also on `macos` and `windows`, so the platform-marked wheels are audited (Q21) |
| 9b | `.github/workflows/record-capacity.yml` (new) | the scripts' real-network check: a `record` job runs the pasted lines at the pull request's head commit with the real uv download on the three operating systems, and a `checksums` job checks the scripts' four uv checksums against uv's published `.sha256` files; only on a pull request that changes the scripts, `node/seriatim_node/`, either `pyproject.toml`, `uv.lock` or the workflow itself (a path filter), and on manual dispatch (CP9, S4b-1r) |
| 10 | `tests/fixtures/probes/nvidia_a1.json`, `nvidia_a2.json`, `nvidia_b.json`, `apple.json`, `none.json`, `failure.json` (new) | the recorded fixtures, one file per group (Q14), the NVIDIA group in one file per S4b-2 part (§9) |
| 11 | `tests/node/test_capacity.py`, `test_probe_raw.py`, `test_nvidia.py`, `test_apple.py`, `test_host.py` (new) | M1 to M17, K-CAP1, CP4, CP6 to CP8 |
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
the ID K-CAP1. Q16 is ruled (a): capacity is not redacted, so the contract stays as it is.

## 2. Modules and functions

### 2.1 `capacity.py`

#### The report

S4c adds `Device.other_used_bytes`, other programs' memory on the device: see
[TD-slice-4c §2.5](TD-slice-4c.md#25-reporting-other-programs-memory-134).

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
    unexpected_names: tuple[tuple[int, str], ...] = ()  # (PID, basename) for the log, Q20


def unavailable(error: str) -> Measured  # source unavailable, no figures, the fixed error
def report(m: Measured, context: Context, measured_at: str) -> dict[str, object]
```

`report` builds the `Capacity` document in the order S4a's staged report and Appendix A use:
`source`, `usable_bytes`, `basis`, `transition`, `devices`, the Apple fields
(`total_bytes`, `wired_limit_mb`, `memory_pressure`, `pressure_error`), the three settings,
`measured_at`, `error`, `warnings`. A key whose branch the contract doesn't name is left out
(`transition` unless true, `warnings` unless any, the Apple fields unless `apple-metal`,
`pressure_error` and `error` unless set), so every report validates against `Capacity`
(CP2's check) and K-CAP1. **`unavailable` is one shape** on every platform: `usable_bytes` and `basis` null, no
devices, an `error` from §4's fixed list. `Context` is the three settings of REQ-16
(`default_num_ctx`, `kv_cache_type`, `flash_attention`), reported in every report, the
`unavailable` and `none` ones included, null when unset (§2.6).

**Imports.** `capacity.py` imports `probe_raw`, `anyio` (the sampler's event) and the
standard library; it names
`app.RequestLog` in annotations only, under `TYPE_CHECKING`, so it never imports `app`.
`config.py` imports `probe_raw` alone (§2.6), which imports nothing of the package. `app.py`
imports `capacity` at its top, and `host`, `nvidia` and `apple` inside the function that
builds the sampler, as it imports `exposure` (app.py:518), so `psutil` loads only there.
No import cycles: `app` → `config` → `probe_raw`, and `app` → `capacity` → `probe_raw`.

#### The `Host` interface (REQ-16, "pluggable probes")

Every probe reads the machine through one interface, so a probe is pure logic over it, and a
fixture can stand in for the machine:

```python
class Host(Protocol):
    platform: str  # sys.platform, or the recording's
    def which(self, name: str) -> str | None  # the absolute path found on PATH, or None
    def run(self, argv: Sequence[str], timeout_s: float) -> Ran  # argv[0]: a path `which` gave
    def api_ps(self, timeout_s: float) -> PsRead  # Ollama's /api/ps, read now
    def service_tree(self, service: str, timeout_s: float) -> Tree  # the service's process tree
    def find_ollama_service(self, default: str) -> Found  # the capture tool's lookup only (§2.4)
    def sysctl(self, name: str) -> int | SysctlMissing | SysctlFailed
    def metal(self) -> Metal | None  # None: Metal can't be read


@dataclass(frozen=True)
class Ran:
    exit_code: int | None  # None: timed out (and killed)
    stdout: str
    overflow: bool = False  # stdout passed OUTPUT_CAP: killed, and the output is malformed
    refused: bool = False  # not started: an abandoned child still lives (§2.4); exit_code None


@dataclass(frozen=True)
class Tree:
    pids: frozenset[int]
    error: str | None  # set when the tree couldn't be read: attribution is unavailable
    warnings: tuple[str, ...] = ()  # the tree is read, but less than whole (cgroup v1, §2.4)


@dataclass(frozen=True)
class Metal:
    has_unified_memory: bool
    recommended_max_working_set: int


@dataclass(frozen=True)
class Found:  # which service runs Ollama; read by the capture tool, never by a probe
    service: str | None  # None: not found
    reason: Literal["default", "only match", "no match", "several match", "not supported"]
```

`PsRead` is `status.loaded_models`'s result, `(list | None, error | None)`, so the probe
reads `/api/ps` with S4a's strict rules and fixed errors. A probe is a function
`(host, settings, deadline) -> Measured` and never raises: any exception inside it becomes
`unavailable` with the error `capacity probe failed: <type>`, and an `ERROR` line with the
type only (§2.8). The probe for a new platform is one more such function and one row of the
selection (below); the gate and the router never change (REQ-46).

**The deadline.** `deadline` is a monotonic instant. Each command's timeout is the smaller of
`COMMAND_TIMEOUT_S` (2 s, REQ-16's figure) and what is left (`run(argv, min(2, deadline -
now))`), and a step that would start with nothing left (the clock at or past the deadline)
ends the probe (§2.2, "The deadline"; Q3). A command whose timeout was what was left (under
2 s), and which ran out, was **cut** by the deadline, whatever the clock reads after it: a
host can't time a command out before its timeout. One that ran out its own 2 s **timed
out**. The two are reported differently (§2.2). `service_tree`'s and `api_ps`'s errors don't
say whether they timed out, so one is a cut when its timeout was what was left and the
clock, read when it returns, is at or past the deadline less `nvidia.CUT_SLACK_S` (0.05 s:
Python's `time.monotonic` on Windows ticks every ~15.6 ms, so it can read short of a
deadline it has passed). After a cut the probe makes no
further call and returns, so a probe ends by the deadline plus one `run`'s post-kill wait
(`KILL_WAIT_S`, §2.4) and its own arithmetic.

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
    def recording(self, cuda_visible_devices, cuda_device_order, ollama_service) -> Recording
class ReplayHost:  # answers each call from a recording; single use
    calls: list[str]  # the calls made, by kind, for the tests (M8, M12)
    attempts_used: int  # the recorded attempts the replay reached (M15)
def parse_recording(doc: object) -> Recording  # strict; any other shape is a ReplayError
def load_recording(path: Path) -> Recording  # parse_recording of a file; unreadable: ReplayError
def recording_json(r: Recording) -> dict[str, object]  # Appendix A's JSON, as parse_recording reads it
```

`Recording` is a frozen dataclass of the JSON's parts: the platform, the three settings,
`which`, `sysctl`, `metal` (with `metal_recorded`, since a recorded `null` differs from no
answer), `found` and the `Attempt`s, each the five answers of one attempt.

A **recording** is JSON (Appendix A): the `platform`, the settings in force
(`cuda_visible_devices`, `cuda_device_order` and `ollama_service`), and the answers in two
parts, named by the kinds of call:
- **`once`**, the calls a measurement makes at most once, keyed: `which` by command name,
  `sysctl` by OID name, `metal`, and the capture tool's `find_ollama_service` (§2.7), which
  no probe asks for;
- **`attempts`**, a list of whole samples, each the five calls of one NVIDIA attempt in
  §2.2's order: `inventory_a` (a `run` of `INVENTORY`), `apps` (a `run` of `APPS`),
  `service_tree`, `api_ps` and `inventory_b` (a `run` of `INVENTORY`). A `run` is named by
  its query (argv's second element); the first `INVENTORY` run of an attempt is
  `inventory_a`, the second `inventory_b`. (On Linux, `service_tree`'s own `systemctl` run
  is inside the `service_tree` answer, not a separate `run`.)

`ReplayHost` answers a `once` call from its key, and the calls of the probe's *k*-th attempt
from the *k*-th recorded attempt, in order: a call out of that order (an `apps` before
`inventory_a`, say) or past the last recorded attempt raises `ReplayError`, as does a `once`
key the recording lacks. Both hosts check the order first and move only for a call they
answer: `RecordingHost` runs or reads nothing for a refused call. **Each measurement replays from the start**, so a sidecar running on
a fixture measures the same thing every time. `ReplayError` becomes `unavailable`
(`capacity probe failed: ReplayError`), which the M tests assert never happens for a good
fixture (M15). A replayed timeout (`exit_code: null`) returns at once: a fixture never
sleeps; whether it was a cut or a timeout is told by the timeout it was given, which the
injected clock sets, as in M7.

**The recording doesn't depend on the probes.** `seriatim_node/capture.py` (§2.7) records a
fixed script of raw calls, not what a probe asks for, so it works from S4b-1, before
`nvidia.py` and `apple.py` exist. A probe that stops early (the first attempt agrees, or an
inventory fails) uses a prefix of the recorded attempts; the rest are left unused, which
replay allows after the last attempt used, and nowhere else. A `once` answer the probe
doesn't ask for (the script's `which` on `darwin`, say) is allowed too. Each fixture case
states `attempts_used`, the number of recorded attempts its replay reaches, which M15
checks. A committed case may drop the recorded attempts after `attempts_used`, since replay
never serves them; it says so (`"trimmed": true`), so the 15-file and byte gates hold (§9).

#### Which probe runs (Q2)

```python
Probe = Callable[[Host, float], Measured]  # (host, deadline)
NvidiaProbe = Callable[[Host, str, float], Measured]  # (host, nvidia-smi's path, deadline)
def select(host: Host, choice: ProbeChoice, *, nvidia: NvidiaProbe, apple: Probe) -> Probe
```

S4b-1a builds the skeleton: the rules below, with the two probes passed in, so it is tested
with fakes before they exist. S4b-2 and S4b-3 pass `nvidia.probe` and `apple.probe` (each
bound to its settings and clock), and M12 tests the selection with them. S4b-3 adds
`measurement(new_host, choice, *, nvidia, apple)`, the sampler's `measure`: a host for each
measurement, the probe `select` reads from it, run to the deadline (S4b-3's details, 1).

`SERIATIM_NODE_CAPACITY_PROBE` is `auto` (the default), `nvidia-smi`, `apple-metal`,
`none` or `cpu-only` (Q2, #313):
- **`auto`:** on macOS (`platform == "darwin"`), the Apple probe, which itself decides
  between `apple-metal` and `none` (§2.3). Anywhere else, the NVIDIA probe when `nvidia-smi`
  is on PATH, otherwise `none`. A Linux or Windows host with no `nvidia-smi` is a host with
  no supported GPU, as REQ-16's `none` describes (or one whose `nvidia-smi` is missing from
  PATH, so REQ-19a treats it as no evidence of a node without a GPU: TD-slice-4c §2.3, #313);
- **`nvidia-smi` or `apple-metal`:** that probe, always. A pinned NVIDIA probe with no
  `nvidia-smi` on PATH is `unavailable` (`nvidia-smi not found`), never `none`, so an
  operator who pins it learns that a GPU node lost its tool, instead of seeing "no GPU";
- **`none`:** `source: none` without running anything.
- **`cpu-only`:** as `none`. It differs only in the hand-off, where it is the operator's
  word that the node has no GPU (TD-slice-4c §2.3, #313); a pinned `none` is not.

The selection is read at each measurement, from the host (so `which` is a `once` call,
recorded and replayed like any other). The NVIDIA probe runs the path `which` returned.

#### The sampler (REQ-16, "Freshness"; Q5, Q6)

S4c adds `CapacitySampler.fresh()`, a measurement started after the call, and numbers
the measurements: see
[TD-slice-4c §2.5](TD-slice-4c.md#25-reporting-other-programs-memory-134).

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
    def last(self) -> dict[str, object] | None  # the last report, never measuring (Q5)
```

`GRACE_S` is `KILL_WAIT_S` (1 s, §2.4) plus 0.5 s: 1.5 s. The three constants, with `COMMAND_TIMEOUT_S`, live in `capacity.py`, which `host.py` imports for them and for the `Host` types. A command cut at the deadline can
take `KILL_WAIT_S` after it to return (§2.4), and the 0.5 s is for the probe's own work, so
a measurement whose last command was cut still hands its result back before the waiters
give up, and an earlier complete attempt is reported, not lost (§2.2, "The deadline").

- **On demand, with a 5 s cache** (Q5). `get()` returns the cached report while it is at most
  `max_age_s` old, its age measured on the monotonic `clock` from the instant the
  measurement's result reached the loop, never from `measured_at` (a wall-clock string that
  can step). Otherwise it starts a measurement. A failed measurement (`unavailable`) is
  cached like any other, so a failing node measures at most once per 5 s however often
  status is polled.
- **One measurement at a time.** Requests that arrive while a measurement runs wait for that
  one; none starts a second. So `get()` makes at most one measurement per 5 s, however often
  status is polled; one NVIDIA measurement is up to 4 attempts of 3 `nvidia-smi` runs
  (§2.2). The 5 s rule is `get()`'s: S4c's `fresh()`, which `online` calls, never reports
  figures from a measurement started before the call, but may share one started after it,
  still one measurement at a time
  ([TD-slice-4c §2.5](TD-slice-4c.md#25-reporting-other-programs-memory-134)).
- **In a thread of its own** (Q6). The probe is synchronous code: it runs in a **daemon**
  thread started for the measurement, which hands its result back with the event loop's
  `call_soon_threadsafe` and never waits for the loop to take it, as S4a's listing does after
  #159 and #164 (TD-slice-4a §2.1, step 1). The loop's side sets an `anyio.Event` the waiters
  await.
- **Bounded.** Each measurement has a **give-up instant**, its start plus `timeout_s +
  GRACE_S`, and every waiter waits until then at most, so a request that joins late waits
  less, never longer. Every command in the probe has its own timeout inside the deadline, so
  the thread normally ends first. If it hasn't (a Metal call that never returns, say), the
  waiters get `unavailable` with `capacity probe timed out`, which is cached as any report
  is. With no waiter left (the only one was cancelled), the first `get()` after the give-up
  instant records and caches the same report (or the hand-back does, if the result comes
  first, below), so the sampler needs no timer of its own. While that thread still runs, no new one starts, and each `get()` past the cache answers
  `capacity probe timed out` at once, as S4a's check answers `listing_failed` while an
  earlier listing still runs. If it never returns, that lasts until the sidecar restarts
  (above, "A call that never returns").
- **A late result is dropped.** A result that reaches the loop after its give-up instant is
  discarded, not cached: it describes a moment older than the timeout report that replaced
  it. If no waiter recorded the timeout (the only one was cancelled, no `get()` since), the
  hand-back records and caches it. The thread's end only clears the "still running" mark,
  so the next `get()` past the cache starts a fresh measurement (M14). A thread that ends
  after its loop closed, when no hand-back can run, first sets its run's `finished` flag (a
  `threading.Event`), which the next `get()` reads on any loop: it is held no longer.
- **Cancellation.** A waiter that is cancelled (its client went away) only stops waiting; the
  measurement goes on and its result, if it reaches the loop before the give-up instant, is
  cached for the next request.
- **`measured_at`** is the moment the reported figures describe: the probe's `at` when it
  sets one (NVIDIA: the wall clock when the reported attempt's inventory B returned, §2.2,
  which for a fallback is the last complete attempt's B, not the end of the measurement),
  otherwise the wall clock when the measurement ended (Apple, `none`, `unavailable`).
- **`last()`** returns the cached report, whatever its age, and never measures: None before
  the first measurement, and after the cache ages out the last report still, with its
  `measured_at`. It goes stale when nobody polls status, which is why S4d may read `get()`
  instead (Q5).
- **The logs** (§2.8) are the sampler's: it compares each report with the previous one for
  the `capacity` line, and writes `capacity_tree_name` for each of `Measured.unexpected_names`
  whose PID it has not logged before. The probes take no log.

### 2.2 `nvidia.py` and `probe_raw.py` (REQ-16, NVIDIA)

```python
# nvidia.py: the probe
def probe(host: Host, path: str, deadline: float, *, settings: NvidiaSettings,
          clock: Clock = SYSTEM_CLOCK) -> Measured
# path: nvidia-smi's, as `which` gave it; bound to settings and clock (functools.partial),
# it is §2.1's NvidiaProbe. Clock: `monotonic` for the deadline, `wall` for `Measured.at`.
# NvidiaSettings: `ollama_service`, and `visible`, CUDA_VISIBLE_DEVICES as parse_visible
# gives it (`all` by default).
def ps_vram(models: list[Any]) -> int | None  # Σ size_vram; None: a model's is not valid

# probe_raw.py: the raw calls, imported by nvidia.py, config.py and the capture tool
def parse_inventory(stdout: str) -> list[InventoryRow]  # raises Malformed
def parse_apps(stdout: str) -> list[AppRow]  # raises Malformed
def parse_visible(value: str | None, order: str | None) -> Visible  # raises ValueError (§2.6)
def is_ollama(process_name: str) -> bool  # its basename in OLLAMA_EXECUTABLES (below)
def default_service(platform: str) -> str  # §2.6's per-platform default
```

`probe_raw.py` holds what the capture tool (S4b-1) and `config.py` (S4b-4) share with the
probe: `INVENTORY`, `APPS`, the two parsers and their row types, `parse_visible`,
`OLLAMA_EXECUTABLES` with `is_ollama`, `DEVICE_ORDERS`, `check_service` (§2.6's rule) and
`default_service`. It imports the standard library only, so `config.py` imports it without
importing `app` or `capacity`. It arrives in S4b-1 with its test, M17 (§9).

#### The commands (Q12)

```python
INVENTORY = (
    "nvidia-smi",
    "--query-gpu=index,uuid,name,memory.total,memory.used,memory.free,pci.bus_id",
    "--format=csv,noheader,nounits",
)
APPS = (
    "nvidia-smi",
    "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
    "--format=csv,noheader,nounits",
)
```

REQ-16's inventory query plus `pci.bus_id` (Q12), which the index rule needs. Each output is
read as UTF-8 (undecodable bytes replaced), one row per non-blank line, fields split on `,`
and stripped of spaces and tabs. Lines are split on `\n` alone, each less one trailing `\r`,
never by `str.splitlines`, which also breaks on `\x0b`, `\x0c`, `\x1c` to `\x1e`, `\x85`,
U+2028 and U+2029: such a character in a process's path stays in its field, so it can
neither make the query malformed nor forge a row. **`\n` itself is the one separator the
parser can't defend against:** a POSIX path may hold it, and if `nvidia-smi` prints it
unescaped (unknown), a user who can start a GPU process can add a row. It is an **accepted
residual risk**, within bounds (proposed in S4b-2b, its details' gap 6): such a row counts
only if its PID is in Ollama's tree and its UUID in the inventory; `ollama_used ≤
min(used_A, used_B)` limits what it can credit (a breach is retried, and on the last
attempt gives the fallback); and usable memory stays capped at the total. A decimal field is at most
30 ASCII digits. Then:
- **an inventory row** has at least 7 fields: the first two are `index` and `uuid`, the last
  four `memory.total`, `memory.used`, `memory.free` and `pci.bus_id`, and `name` is what lies
  between, joined back with `,`, so a name with a comma still parses. `index` and the three
  memory fields must be decimal integers; anything else (`[N/A]`, `[Not Supported]`, a sign)
  makes the inventory **malformed**. So does `memory.used` or `memory.free` above
  `memory.total`, and a repeated UUID or index, so no report can break `Capacity`'s
  arithmetic (K-CAP1);
- **an apps row** has at least 4 fields: `gpu_uuid` and `pid` first, `used_memory` last, and
  `process_name` between, joined with `,` (a Windows path may hold one). `pid` must be a
  decimal integer. `used_memory` is an integer, or a bracketed value (`[N/A]`, and any other
  `[...]` such as `[Insufficient Permissions]`), which is **unknown** (Q12). A row with fewer
  fields, or a `gpu_uuid` not in the **unfiltered** inventory A, makes the process query
malformed (a row on a device `CUDA_VISIBLE_DEVICES` hides is well-formed, below).

#### One sample

One attempt is REQ-16's four steps, in order, with the tree read after the second:
1. **Inventory A** (`run(INVENTORY)`). A timeout at its own 2 s or a non-zero exit is
   **fatal**: `unavailable` (`nvidia-smi timed out`, `nvidia-smi exited <code>`); a malformed
   or overflowing one too (`malformed nvidia-smi output`). An inventory with no rows is
   `unavailable` (`nvidia-smi listed no devices`): a host with `nvidia-smi` and no device is
   not "no GPU" but a broken one. A `run` refused because an abandoned child still lives
   (§2.4) is fatal too, with its own error (`an abandoned probe command is still running`).
2. **Processes** (`run(APPS)`). Three outcomes, kept apart: **succeeded and empty** (exit 0,
   no rows); **failed** (a timeout at its own 2 s, a refusal, or a non-zero exit:
   attribution unavailable for every device); **malformed** (fatal: `unavailable`,
   `malformed nvidia-smi output`).
3. **The tree** (`service_tree(settings.ollama_service, …)`), read after the process query,
   so every Ollama process the query lists already existed when the tree was read. A tree
   with an error makes attribution unavailable for every device; its warnings go into the
   report.
4. **Ollama's view** (`api_ps`): `Σ size_vram` over `/api/ps`'s models (`ps_vram`), or
   failed. Each model's `size_vram` must be an integer, not a bool, and 0 or more; a model
   whose `size_vram` is missing or anything else makes the read count as **failed**, as an
   unreadable `/api/ps` does, so no credit is ever negative or fractional and the probe never
   raises on it.
5. **Inventory B**, as step 1.

**A step cut by the deadline** (§2.1) is none of these: not `nvidia-smi timed out`, not a
failed process query that would earn a fallback basis, not a failed `/api/ps`. The attempt is
**incomplete**, and "The deadline" below decides. A fatal step ends the measurement at once
with its error, whatever earlier attempts gave: a tool that fails is reported as failing.

**The tree is read in each attempt**, not once per measurement. A model load starts a new
runner, and the retries exist for exactly that moment: with a tree read once, a retry that
agrees would list the new runner's row in the process query with a PID outside the stale
tree, and credit its memory to another program, with no warning (M2). The cost is one
`psutil` walk per attempt, and on Linux one `systemctl` run, which is fast beside
`nvidia-smi`'s.

#### Which devices (REQ-16, "Which devices"; Q10, Q11)

The visible set comes from `SERIATIM_NODE_CUDA_VISIBLE_DEVICES`, parsed at load (§2.6):
- **unset:** every device of the inventory;
- **empty, or exactly `-1`:** `source: none` with the warning `CUDA_VISIBLE_DEVICES hides
  every GPU`, and `nvidia-smi` is never run;
- **full UUIDs** (`GPU-` and the whole UUID; the hex part compared case-insensitively, the
  `GPU-` prefix as written, since load accepts only `GPU-`, §2.6): the inventory rows
  with that `uuid`;
- **indices** (only with `SERIATIM_NODE_CUDA_DEVICE_ORDER=PCI_BUS_ID`, Q11): the inventory
  sorted by `pci.bus_id` (compared as text, case-insensitively), and index *n* is the *n*-th
  row. `nvidia-smi`'s own `index` is never used for this. An inventory whose bus ids are
  not all known and distinct (one empty, bracketed such as `[N/A]`, or repeated,
  case-insensitively) can't be ordered: `unavailable`, `pci.bus_id unknown or repeated:
  CUDA_VISIBLE_DEVICES indices cannot be mapped` (proposed in S4b-2b). UUIDs and an unset
  value read no bus id;
- **an entry that matches nothing** (a UUID not in the inventory, an index past its end):
  `unavailable`, `CUDA_VISIBLE_DEVICES entry matches no device`;
- **a `MIG-` entry:** `unavailable`, `MIG devices are not supported`. It is well-formed, so
  load accepts it (§2.6); the probe refuses it.

**The order.** Each inventory and the process query are first parsed and validated
**unfiltered**: field counts, integers, repeated UUIDs or indices, and every apps row's
`gpu_uuid` against inventory A's full list. Only then is the filter applied, to inventory A
and inventory B; the apps rows need no filter of their own, since each is read only
through a visible device's UUID, so a process on a hidden GPU is neither malformed nor
counted (M8). From there on a device outside the set is never
reported, checked or counted, the consistency check compares the visible devices only, and
"one visible device" (the fallback below) counts after the filter. An index entry maps
through the unfiltered inventory's bus-id order, each inventory's own; an entry that matches
nothing in A or in B is fatal there (proposed in S4b-2b). **As built,** the visible set is
chosen from each inventory as soon as it is validated, so an entry that matches nothing in
inventory A (or bus ids that can't be ordered) ends the measurement right after A, before
the process query runs; the process query, when it runs, is still validated whole before
any of its rows is read through a visible device. A `MIG-` entry, an empty value and `-1` are answered before any run.

#### Whose memory (REQ-16, "Whose memory it is")

- **The tree** is `Tree.pids`. A row counts as Ollama's only if its `pid` is in it. A row
  whose executable is named like Ollama but whose PID is outside the tree is another process
  (M2).
- **The names are a cross-check only** (Q20). A process row whose PID is in the tree but
  whose `process_name`'s basename (case-insensitive, after the last `/` or `\`) is not one
  of `OLLAMA_EXECUTABLES` (`ollama`, `ollama.exe`, `ollama_llama_server`,
  `ollama_llama_server.exe`) is still counted, and its `(pid, basename)` goes into
  `Measured.unexpected_names`, which the sampler logs once per PID (§2.1, §2.8). The tree's
  own processes without a GPU row are not compared: on Windows the service's main PID is the
  WinSW wrapper (SPEC §7.3), which would be logged on every node. A `process_name` that is
  wholly bracketed (`[Insufficient Permissions]`, as a non-admin `nvidia-smi` on Windows
  prints it) is **unknown**, not unexpected: the row is counted by the tree's rule, and
  nothing is logged (Q20; proposed in S4b-2b).
- **Attribution is unavailable for a device** when the tree has an error, when the process
  query failed, or when any of the tree's rows on that device has unknown `used_memory`.
  Otherwise attribution is **available**, and `ollama_used` is the sum of the tree's rows on
  the device (0 with none: an idle GPU is normal). An unknown `used_memory` on a row outside
  the tree changes nothing: that memory is in `memory.used` already.
- **The cross-check.** With one visible device whose attribution is available, if
  `/api/ps`'s `Σ size_vram > 0` and no tree row on it has memory, the sample counts as a
  failed check (retried; if the last complete attempt's check fails, Q18's fallback, below).
  Where attribution is already unavailable (WDDM's `[N/A]`
  rows, a tree error, a failed process query), the cross-check is not evaluated: there is
  nothing for it to doubt, and the fallback applies from the first attempt.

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
- **check failed:** the inventories agree, but a check fails on a device whose attribution
  is available (`ollama_used ≤ min(used_A, used_B)`, or the cross-check above). Both checks
  test attribution, so neither is evaluated on a device where it is unavailable: a
  `free_plus_ps` credit is bounded by `total − free` by construction, and is not checked;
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

**The deadline.** A step starts only while time is left: with the clock at or past the
deadline the attempt is cut. Each command's timeout is the smaller of 2 s and what is left
(§2.1), and so are the tree's and `/api/ps`'s; which of their failures are cuts is §2.1's
rule (a run's timeout under 2 s; the tree's or `/api/ps`'s error with the clock within
`CUT_SLACK_S` of the deadline or past it). If the
deadline cuts an attempt short, that attempt is incomplete and ignored, the probe makes no
further call, and the last **complete** attempt decides as above. If no attempt completed,
the result is `unavailable`, `capacity probe timed out`. So the deadline
shortens the retries; it never turns a measured disagreement into a failure, nor a cut
command into a tool failure. One attempt is three `nvidia-smi` runs, a tree read and an
`/api/ps` read: at
about 0.7 s per run, as some Windows drivers take, an attempt needs over 2 s, which is why
the default is 10 s (Q3).

### 2.3 `apple.py` (REQ-16, Apple Silicon)

```python
def probe(host: Host, deadline: float) -> Measured
PRESSURE = {1: "normal", 2: "warn", 4: "critical"}
```

In order, the first rule that applies:
1. **Apple Silicon.** `host.metal()` first. If it gives a `Metal` whose
   `has_unified_memory` is false, `source: none`, and nothing more is read. Otherwise,
   whether Metal gave one or None (the binding isn't installed, its import fails, or
   `MTLCreateSystemDefaultDevice()` returns None), `sysctl hw.optional.arm64` must be 1:
   Metal's flag alone is not enough, since an Intel Mac's integrated GPU reports unified
   memory too, and REQ-16 makes such a Mac `none`. `SysctlMissing` (an unknown OID, as on an
   Intel Mac) and any value but 1 are `source: none`; any other failed read is `unavailable`
   (`hw.optional.arm64 unreadable`), Metal readable or not (S4b-3's details, 12).
2. **The total.** `sysctl hw.memsize` → `total_bytes`. Unreadable: `unavailable`
   (`hw.memsize unreadable`).
3. **The wired limit.** `sysctl iogpu.wired_limit_mb` → `wired_limit_mb`: the value (0 when
   unset), or null when the read fails or the OID is missing, which is not a probe failure.
4. **The budget:**
   - `wired_limit_mb > 0`: `usable_bytes = min(wired_limit_mb × MIB, total_bytes)`,
     `basis: wired_limit`, whether Metal is readable or not;
   - else, Metal readable: `usable_bytes = min(recommended_max_working_set, total_bytes)`,
     `basis: recommended_working_set` (capped as the wired limit is; S4b-3's details, 13);
   - else: `unavailable` (`no GPU budget: wired limit unset and Metal unreadable`). There is
     no fallback to a fraction of RAM.
5. **Pressure.** `sysctl kern.memorystatus_vm_pressure_level` through `PRESSURE`. Any other
   value, or a failed read: `memory_pressure: null` and `pressure_error` (`pressure level <n>
   not mapped`, or `pressure level unreadable`). The rest of the report stands.

`devices` is always empty. Memory other programs use is not subtracted (REQ-16, "The
limitation"). Figures no Mac gives (a total of 0 or less, a negative wired limit or working
set) are read as S4b-3's details, 2, give them.

### 2.4 `host.py` (the real host)

The only module with OS calls. Each method is short, and every branch a fixture can't reach
is listed in §8.1's survivors.

`OUTPUT_CAP = 1 * MIB` and `PS_BODY_CAP = 1 * MIB` are the module's two caps, written through
`MIB` (M16); `KILL_WAIT_S` (1 s) bounds the whole wait after a kill, the reader's and
`wait()`'s together.

- **`which`:** the absolute path of the first match, or None, resolved once per measurement.
  It searches the entries of `PATH` only, skipping empty and relative entries, and on Windows
  tries each `PATHEXT` extension, lower-cased (so the path ends `nvidia-smi.exe`); it never searches the current directory (Windows'
  `shutil.which` can, unless `NoDefaultCurrentDirectoryInExePath` is set, so it isn't used).
  `run` executes that path as `argv[0]`, never a bare name, and never through a shell.
- **`run`:** `subprocess.Popen(argv, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL)`, no shell,
  decoded as UTF-8 with undecodable bytes replaced, in a process group of its own: `start_new_session=True` on POSIX; on Windows
  `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`, with the child assigned at once to a job
  object of its own (`CreateJobObjectW`, `AssignProcessToJobObject` through `ctypes`, with
  the handles typed so 64-bit handles pass whole). `run`, `sysctl` and `metal` use the real
  OS whatever platform `RealHost` is given; `which` and the service lookups follow the given
  one. A `timeout_s` of 0 or less is `Ran(None, "")` at once, with nothing started.
  - **Bounded reads.** A reader thread reads `stdout` in chunks of 64 KiB into a buffer until
    end of file or until the buffer passes `OUTPUT_CAP`; the caller waits for it at most
    what is left of `timeout_s`, counted from before the `Popen`. The output is never held
    whole beyond the cap. If the reader thread can't start, the child is killed and its
    pipe and job closed, and `run` raises (the sampler's `capacity probe failed`).
  - **Kill the tree.** On a timeout, or once the cap is passed, the whole group is killed
    (`os.killpg(pgid, SIGKILL)`; `TerminateJobObject`), so a grandchild that holds the pipe
    dies with the child. Then the reader and `wait()` share one wait of at most
    `KILL_WAIT_S`, measured from the kill, so `run` returns at most `timeout_s +
    KILL_WAIT_S` after it started (CP4), inside the sampler's `GRACE_S` (§2.1). A timeout
    returns `Ran(None, "")`; the cap returns `Ran(<code>, "", overflow=True)`.
  - **Bounded waits.** If, after the kill, the pipe still hasn't closed or the child hasn't
    been reaped within `KILL_WAIT_S` (a process in uninterruptible sleep in a hung driver
    holds both until it wakes), `run` returns as above and **abandons** the child and its
    reader, a daemon thread. While the abandoned child **or its reader** is still alive (a
    grandchild that left the group, by `setsid`, can hold the pipe after the child is
    reaped), and while another `run` is in flight, `run` starts nothing and returns
    `Ran(None, "", refused=True)` at once, so a driver that hangs every `nvidia-smi`
    leaves one stuck process and reader, not one per measurement. Once both have ended the
    child is dropped, and its job handle and pipe closed. A refused inventory is reported as
    `an abandoned probe command is still running`, not as `nvidia-smi timed out`, since the
    child left behind may be `systemctl` (below); a refused process query is a failed one.
  - **Not started.** A `Popen` that raises `OSError` (the command removed since `which`, or
    not executable) starts nothing and returns `Ran(127, "")`, a non-zero exit as a shell
    reports it, so it is a failed run (§2.2) and `systemctl`'s is `Ollama service not found`,
    as with no `systemctl` on `PATH`; `run` raises for none of these.
  - **Limits.** On Windows, a grandchild started in the instant between `Popen` and the job
    assignment escapes the job; `nvidia-smi` starts none. `stderr` goes to `DEVNULL`: it never
    reaches a log or the report.
- **`api_ps`:** a synchronous `httpx.Client` of the probe's own, so the probe never borrows
  the status, health or ungated client (Q6). It is built with `app.new_client`'s settings,
  restated here since `host.py` doesn't import `app`, except the shared `verify=UPSTREAM_TLS`
  (#183): this read runs on a helper thread, off the event loop. The settings: `http1` only,
  `trust_env=False` (an environment proxy never carries a loopback read),
  `follow_redirects=False`, no default headers, a cookie jar that stores nothing, the base
  URL `ollama_url`, one connection, and every phase's timeout the time left. The client is
made **per call** and closed when the read ends, so no connection outlives a read. It sends
  `Accept-Encoding: identity`, and reads the body as S4a's `status.read` does: a 200 with
  another `Content-Encoding` is unreadable, and a body past `PS_BODY_CAP` is `/api/ps
  response too large`. **The whole read is bounded:** it runs in a daemon helper thread that
  the caller joins for the time left, so a body that drips, each chunk inside the read
  timeout, still ends at the deadline, as `ollama unreachable`. The helper checks the
  deadline between chunks and, once it has passed, closes the response and the client
  itself, so it ends within one read timeout of the deadline and its socket is closed, as
  S4a's `status.read` closes its socket at its total bound. Response headers that drip keep
  each read inside its timeout and the helper in `stream()`, so while an earlier call's
  helper still lives a call is `ollama unreachable` at once and starts none: at most one
  helper is stuck, since the helper is started under the same lock that checks it. A
  `timeout_s` of 0 or less is `ollama unreachable` at once, with no helper. Its result goes through `status.loaded_models`, with S4a's
  fixed errors (CP8).
- **`service_tree(service, timeout_s)`** (Q8). `timeout_s` is the time left, as for a
  command:
  - **Windows** (Service Control Manager): `psutil.win_service_get(service).pid()`. A
    missing service or a stopped one (PID 0 or None) is the error `Ollama service not
    found`;
  - **Linux** (systemd): `systemctl show --property=MainPID --value -- <unit>` through `run`,
    with `--` so the unit can never be read as an option (load also refuses a leading `-`,
    §2.6), and with `run`'s timeout `min(2, timeout_s)`; 0, anything but 1 to 30 ASCII
    digits (`probe_raw`'s decimal bound, which `cgroup.procs`' entries share), or a
    non-zero exit is `Ollama service not found`, and so is a host with no `systemctl` on
    `PATH` (no systemd, so no service); a timeout or a refusal is `service manager did not answer`. Either
    makes attribution unavailable (the fallback), never an `nvidia-smi` error; a timeout
    whose limit was the time left is a cut (§2.1). The unit's cgroup comes from
    `/proc/<pid>/cgroup`'s unified-hierarchy line (hierarchy ID 0, no controllers), and its
    `cgroup.procs` under `/sys/fs/cgroup` adds every PID in it; either file unreadable
    (`OSError`, or not UTF-8) makes the tree's error `Ollama's process tree is not
    readable`, the main process gone before its cgroup file is read included: a missing
    file can't be told from one `hidepid` hides. On a **hybrid** host (systemd's v1 layout
    with the unified hierarchy beside it, the default on older distributions), the root
    has no `cgroup.controllers` and the unified hierarchy is mounted at
    `/sys/fs/cgroup/unified`: there `cgroup.procs` is read under `unified/`. A host without the unified
    hierarchy (cgroup v1) gets the tree without the cgroup's PIDs and, in `Tree.warnings`,
    `cgroup v1: re-parented runners are not found`, which the probe copies into the
    report's warnings;
  - **macOS:** not built (Q8): the Apple probe never reads a tree, and the NVIDIA
    probe is never selected on macOS by `auto`. A pinned `nvidia-smi` on macOS gets the error
    `service lookup is not supported on this platform`, so attribution is unavailable;
  - **the tree:** that PID, plus `psutil.Process(pid).children(recursive=True)`, plus the
    cgroup's PIDs. `NoSuchProcess` for one process skips it (the main process gone after
    its cgroup was read: the tree keeps its PID and the cgroup's, with no descendants; on
    Windows, its PID); `AccessDenied` anywhere, the
    service's PID on Windows included, makes the tree's error `Ollama's process tree is not
    readable`. The tree holds PIDs only: the
    names the cross-check compares are the process rows' (§2.2, Q20).
  - **For tests,** `RealHost` takes the `psutil` module, the `/proc` and `/sys/fs/cgroup`
    roots and the platform as constructor arguments, defaulting to the real ones, so CP7
    runs every branch above, Windows' and macOS' included, on any OS.
- **`find_ollama_service(default)`**: the capture tool's lookup (§2.7); no probe and no
  sidecar calls it, so it is outside the deadline. In this order:
  - **the default:** if the service `default` exists and runs (Windows: `win_service_get`
    gives a PID; Linux: `systemctl show`'s `MainPID` is not 0, as `service_tree` reads it),
    it is `Found(default, "default")`;
  - **else a match:** a service matches when its process tree holds a process whose
    basename `probe_raw.is_ollama` accepts, not only when its own executable is one of
    `OLLAMA_EXECUTABLES`, so a WinSW wrapper (Q20) whose child is `ollama.exe` matches. On
    Windows, each running service's PID from `psutil.win_service_iter()`, and each Ollama
    process's own PID and its ancestors' through `parents()`: a service whose PID is an
    Ollama process, or an ancestor of one, matches. A PID that hosts more than one service
    (a shared `svchost.exe`, such as Task Scheduler's, under which an Ollama started at logon
    runs) matches none of them. A service whose PID can't be read
    (`AccessDenied` on a restricted service, or `NoSuchProcess`) is skipped, as an
    unreadable process is; an enumeration that fails itself is no match. On Linux, each
    Ollama process's `/proc/<pid>/cgroup` unified line: a path under `/system.slice/` ending
    in `<unit>.service` names the unit, which holds its whole tree. A path under
    `/user.slice/` (a `systemctl --user` unit) names none, since `service_tree` asks the
    system manager, which doesn't know it. Exactly one service
    matched → `Found(<it>, "only match")`; none → `Found(None, "no match")`; more than one →
    `Found(None, "several match")`. `NoSuchProcess` skips a process; `AccessDenied` skips
    it too, so an unreadable process can only lose a match, never invent one;
  - **`darwin`:** `Found(None, "not supported")`, with no call (S4b-R8); the tool never asks
    on `darwin` (§2.7).

  It takes the same injected `psutil`, `/proc` root and platform as `service_tree`, so CP7
  runs every branch on any OS.
- **`sysctl`** (Q17): `sysctlbyname` through `ctypes` on macOS, reading an integer of the
  size the OID gives (4 or 8 bytes). `ENOENT` is `SysctlMissing`; any other errno or size
  is `SysctlFailed`. On other platforms every call is `SysctlFailed`.
- **`metal`:** inside a `try`, `importlib.import_module("Metal")` (by name, so the untyped
  PyObjC module is a `ModuleType` and needs no `type: ignore`); `MTLCreateSystemDefaultDevice()`; None,
  an `ImportError` or any exception gives None; otherwise its `hasUnifiedMemory()` and
  `recommendedMaxWorkingSetSize()`. The import happens in the measurement's thread, on first
  use.

### 2.5 `status.py` and `app.py`

- **`status.build_status`** gains a keyword `capacity: Mapping[str, object]` and puts it where
  `staged_capacity` was; `staged_capacity` and `CAPACITY_NOT_BUILT` are removed. Nothing in
  the document is redacted for capacity (Q16). Its `wall` argument goes too: the request's
  time served only the staged report's `measured_at`, and the report now carries its own.
- **The lifespan** builds the sampler, as it builds the monitor: `create_app(…,
  capacity: CapacitySampler | None = None)`; None builds the real one, over `host.RealHost`,
  or over `ReplayHost(load_recording(probe_fixture))` when `probe_fixture` is set (test mode
  only, §2.6). The sampler's first measurement happens on the first status request, not at
  startup, so nothing about it delays the listener (REQ-19's first check stays the only
  startup wait). The fixture is read at each measurement, as the exposure fixture is read at
  each listing (TD-slice-4a §2.3), and each measurement replays from the start (§2.1). So a
  missing, unreadable or malformed fixture never stops startup: each report is
  `unavailable`, `capacity probe failed: ReplayError` (CP3).
- **The status handler** reads Ollama (`read_ollama`, as S4a) and the capacity (`sampler.get()`)
  **at the same time**, in one task group, then the gate. So status answers within the larger
  of `health_probe_timeout_s` and `capacity_probe_timeout_s + GRACE_S`, never their sum.
- **`create_app` refuses `probe_fixture` outside test mode** (`ConfigError`, the same
  message as `load_settings`), as it refuses the exposure fixture (TD-slice-4a §2.3). It also
  runs `config.check_capacity`, load step 6a's check of `ollama_service` and
  `cuda_visible_devices` (§2.6), so `Settings` built directly can't reach the probes with a
  service name that looks like an option or a visible-devices value the parser refuses.
- **Health is unchanged.** Capacity is information (REQ-16, D14): no probe outcome changes
  health, admission or a refusal.

### 2.6 `config.py`

Load step 6 (test mode only) gains `probe_fixture`; a new step 6a checks the S4b settings:
- **`cuda_visible_devices`** (`str | None`), parsed by `probe_raw.parse_visible` (Q10):
  - unset; empty or exactly `-1` (no device); a comma-separated list of either full UUIDs
    and `MIG-` entries, or decimal indices, without spaces, empty entries or repeats. The
    grammar:
    - a **UUID entry** is `GPU-` then 8-4-4-4-12 hex digits; a **`MIG-` entry** is `MIG-`
      then 8-4-4-4-12 hex digits, the form current drivers list. Both prefixes are matched
      case-sensitively, the hex digits in either case; any other `MIG-` form (the older
      `MIG-GPU-<uuid>/<gi>/<ci>`) is text;
    - an **index** is `0` or a digit 1 to 9 followed by digits, 30 in all at most (§2.2's
      decimal bound): no sign (`+1` and `-1` in a list are refused), no leading zero (`00`,
      `01` are refused);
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
  `-` (exit 2: it is passed to `systemctl`, §2.4), checked by `probe_raw.check_service`. The
  default, `probe_raw.default_service(sys.platform)`, is the service the install script
  creates, as REQ-16 names it: `seriatim-ollama` on Windows, `ollama.service` on Linux
  and, on macOS, S6's launchd label `org.seriatim.ollama` (SPEC §7.4). On macOS no probe
  reads it (Q8): it stays only as the copy REQ-53's check compares with the installed
  service, which a default of `ollama.service` would fail on every Mac;
- **`capacity_probe`:** `auto`, `nvidia-smi`, `apple-metal`, `none` or `cpu-only` (as
  `none`, and the hand-off's word that the node has no GPU: TD-slice-4c §2.3, #313);
  default `auto` (Q2);
- **`capacity_probe_timeout_s`:** a float, `0 < t ≤ 30`, default 10 (Q3).
  It is the ninth float setting, so C9's finiteness test covers it and
  `test_float_fields_are_the_eight_in_the_tds` becomes nine (Appendix B).

The settings arrive in S4b-4, the PR that reads them (§9), as S4a's did.

### 2.7 `capture.py` and `seriatim-capture` (Q13)

The capture tool ships inside the node package, as `node/seriatim_node/capture.py`, with the
console script `seriatim-capture = "seriatim_node.capture:main"` in `node/pyproject.toml`'s
`[project.scripts]`, so a node can run it from the repository with one command, and as
`python -m seriatim_node.capture`, which is how the recording script runs it (below,
S4b-R13's condition). It is a module beside Q9's five, the tool and not a probe. Being under
`node/`, it is mutation-tested with the package (§8.1), and CP5, in `tests/node/test_seriatim_capture.py`,
is its test. It runs on a node, never by CI against hardware:

```
seriatim-capture --out <file> [--attempts N] [--service NAME]
```

It drives `RealHost` through a `RecordingHost` by a **fixed raw-call script**, chosen by
platform alone, with no probe logic, so it runs from S4b-1 (§9). What it shares with the
probe, the query argv, the row parsers, the settings' rules and the service default, it
imports from `probe_raw` (§2.2), which is in S4b-1 too:
- **every platform:** `which("nvidia-smi")`;
- **NVIDIA** (not `darwin`, `nvidia-smi` found): without `--service`, first
  `find_ollama_service(probe_raw.default_service(platform))` (§2.4, "The Ollama service's
  name" below); then `--attempts` whole samples (default 8, at most 32), each `inventory_a`,
  `apps`, `service_tree(<the service>, 2)`, `api_ps`,
  `inventory_b` in §2.2's order with REQ-16's 2 s per call, so a transition, if one happens,
  is caught inside an attempt as the probe would see it;
- **Apple** (`darwin`): `metal()`, then `sysctl` of `hw.optional.arm64`, `hw.memsize`,
  `iogpu.wired_limit_mb` and `kern.memorystatus_vm_pressure_level`;
- **neither** (no `nvidia-smi` off `darwin`): nothing more; the recording is a `none`
  one.

The service whose tree is read, and the recording's `ollama_service`, is `--service` when it
is given (no lookup is made); otherwise the lookup's service, or, when it found none, the
platform's default (`probe_raw.default_service`, §2.6), which then answers `Ollama service
not found`. The other settings are the `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` and `SERIATIM_NODE_CUDA_DEVICE_ORDER` of the tool's
environment; all are checked by `probe_raw`'s `check_service`, `parse_visible` and `DEVICE_ORDERS`
(§2.6's rules); a value they refuse, a bad `--service`, or `--attempts` outside 1 to 32
stops the tool with exit 2 before any call. Ollama's URL is resolved as the sidecar
resolves it: `SERIATIM_NODE_OLLAMA_URL` of the tool's environment, else the
`SERIATIM_NODE_CONFIG` file's `ollama_url`, else `config.DEFAULT_OLLAMA_URL`; it is checked
by the sidecar's rules (an http URL, then `config`'s loopback-literal check), and a bad one,
or a config file that can't be read, is exit 2 naming the setting, never its value (the
file's path is `SERIATIM_NODE_CONFIG`'s value, so its errors are one fixed message). The
script records every device unfiltered; the probe applies the filter on replay.

Replay serves the recorded attempts in order (§2.1), so a case replays exactly what the node
answered; the probe uses as many attempts as it needs. The tool then **sanitises** the
recording before writing it. It parses the two queries' output with `probe_raw`'s parsers,
so it rewrites fields, never free text; a successful run's output they refuse stops the
tool with an error naming the call, and nothing is written:
- device names become `gpu-<n>`, `<n>` the device's position in the UUID map below, which
  numbers the inventories' devices in `index` order first;
- UUIDs become fixed-width placeholders, `GPU-00000000-0000-0000-0000-` and the device's
  position as 12 hex digits (`…-00000000000a` for the eleventh), so every placeholder is a
  valid 8-4-4-4-12 UUID at any device count; `MIG-` UUIDs the same way under `MIG-`. One map
  serves every call **and the recording's settings**: the UUIDs in `cuda_visible_devices`
  go through it, and `ollama_service` and `find_ollama_service`'s `service` become
  `ollama-service`;
- bus ids become `00000000:<nn>:00.0`, `<nn>` two hex digits in the original bus-id order, so
  the placeholders sort as the originals did up to 256 devices, as text and as numbers;
- PIDs become 101, 102, … in order of first appearance (each attempt's process rows, then its
  tree), consistently, so tree membership survives;
- a process row's basename is kept, with its case, only when `probe_raw.is_ollama` accepts
  it (one of `OLLAMA_EXECUTABLES`, compared as the probe compares it). Every other basename
  becomes `proc-0`, `proc-1`, … in order of first appearance, one map across every attempt,
  so the same program keeps one placeholder; the process query lists every compute process
  on the GPU, and another program's name must not reach a public repository; a bracketed
  `used_memory` is kept when it is plain words (`[Insufficient Permissions]`) and becomes
  `[N/A]` otherwise;
- the directories of a path become a fixed placeholder, `C:\placeholder\` for a drive path
  and `/placeholder/` otherwise, always lower-case whatever the original's case, so no user
  name's spelling or case pattern survives; `which`'s path the same way (its basename,
  `nvidia-smi` or `nvidia-smi.exe`, is the tool's own; another, such as a `nvidia-smi.cmd`
  that `PATHEXT` found, stops the tool with exit 1, saying so, and nothing is written);
- `/api/ps` keeps only `name`, `size` and `size_vram` of each model, and each name becomes
  `model-0`, `model-1`, … in order of first appearance, consistently across attempts; a
  `size` or `size_vram` that is not a number (a boolean, NaN or an infinity is not) becomes
  null, which the probe reads as it
  reads any non-integer (§2.2);
- the output of a failed run (a non-zero exit, a timeout, an overflow or a refusal) is **dropped**:
  its `stdout` is recorded as `""`. No probe reads a failed run's output (§2.2), and its text
  is free-form, so it can't be sanitised by rule;
- memory figures are kept: they are the data.

**Checking the sanitising.** A function ships with the tool in S4b-1:

```python
def check_sanitised(recording: Mapping[str, object]) -> list[str]  # problems; []: sanitised
```

It returns one problem per field that is not of the forms above, naming the field: every
UUID, bus id, device name, model name, PID and path directory, including the settings'
`cuda_visible_devices` and `ollama_service` and `find_ollama_service`'s `service`; every
process basename is one of `OLLAMA_EXECUTABLES` or `proc-<n>`; every failed run's `stdout` is
empty; and no key outside Appendix A's shape is present, so a field the sanitiser never
learned of is a problem, not a pass. So is a field of any type `parse_recording` refuses (a
`models` that is not a list or null, a `which` or `sysctl` that is not an object, an
`exit_code` that is not an integer or null: `false` is not 0; an `overflow` or `refused`
that is not a boolean; `pids` that are not a list) and a `size` or `size_vram` that is not
a number or null; `platform` is one of `linux`, `win32` and `darwin`,
and `which`'s and `sysctl`'s keys are the script's own names. A real PID or bus id can look like a placeholder, so
the check also requires the placeholders to be numbered without a gap: the recording's PIDs
are exactly 101 to 100 + their count, and its bus ids' `<nn>` exactly 0 to their count less
one; a value put back falls outside that range, and the field it was first seen in is named.
The tree's errors and warnings and `/api/ps`'s errors must be the fixed strings of §4.
**The tool runs it on its own output** before writing:
any problem → nothing is written, each problem is printed, and the tool exits non-zero. So a
file that exists has passed the check on the machine it came from, before anyone is told to
hand it over. The same function is M15's check of the committed fixtures, CP9's of the scripts'
output, and the dev session's of each file handed over. CP5 tests the function and the tool:
the tool's output over a fake host whose answers hold known names, UUIDs, paths, user names,
model names and a GPU process that is not Ollama has no problem and none of them survives;
each unsanitised form, put back one at a time, is one problem naming its field; and the tool,
with its sanitiser made to miss one form, writes nothing and prints the problem.

It prints the sanitised file and a summary, so whoever runs it can look before handing it
over. The summary says what the tool found, from the raw calls alone, with no probe logic:
the platform; off `darwin`, either the number of devices the first `inventory_a` listed,
or that `nvidia-smi` was found but its inventory failed (with the refusal, an overflow as
`its output passed the cap`, the timeout or the exit, in that order of precedence),
or that no supported GPU tool was found; on `darwin`, whether Metal was readable, its
unified-memory answer or `hw.optional.arm64`'s, and the wired limit as read; and, when a
lookup was made, its result. The summary is for whoever runs the tool to look at, on the
node: it may name the service the lookup found, which the file never does, and it never
leaves the node. Nothing in it is needed elsewhere: the file holds the same facts in
sanitised form. The lookup line gives the lookup's reason and, for the default or the only
match, the real service's name; for no match or several, that the default's tree was read
and that `--service` names a service, with no service named; with `--service`, or with no
`nvidia-smi`, no lookup is made and there is no lookup line. The tool exits 0 once the
file is written, 1 when the recording can't be sanitised, the check finds a problem or the
file can't be written (it is written to a temporary file created exclusively in the
output's directory, so a planted name is never followed, and renamed; any failure removes
it, so no partial file is left), and 2 for a bad argument or setting. The recording goes into a fixture file as one case, with an `expected` report the PR's
author writes by hand from the raw figures (SPEC §8.1, "Independent expectations"), never
from the probe under test.

#### Recording on the nodes (S4b-R13's condition)

S4b-R13 rules (a) on a condition: a recording costs the maintainer one command per machine
and nothing else.
- **One command, through a recording script.** Prerequisites are done by a script, not by
  instructions. S4b-1r (§9) adds `tools/record_capacity.sh` (macOS, Linux) and
  `tools/record_capacity.ps1` (Windows). The repository is public, so on each machine the
  maintainer pastes the one line the dev session's request gives him. `<sha>` is S4b-1r's
  merge commit for the first recordings, and for a later one (after a hardware change, or a
  fix to the tool) the newest commit on `main`; either is a real commit pushed to `main`,
  which the dev session writes into its request. The raw URL and the argument are the same
  `<sha>`:

  ```
  curl --proto '=https' --tlsv1.2 -LsSf https://raw.githubusercontent.com/thurlow-research/seriatim/<sha>/tools/record_capacity.sh | sh -s -- <sha>
  powershell -ExecutionPolicy ByPass -c "& ([scriptblock]::Create((irm https://raw.githubusercontent.com/thurlow-research/seriatim/<sha>/tools/record_capacity.ps1))) <sha>"
  ```

  `sh -s -- <sha>` runs the script from standard input with `<sha>` as its first argument;
  the PowerShell line makes a script block of the fetched text and calls it with `<sha>`,
  which its `param` block takes (checked: the form runs, passes the argument and the named
  overrides, and refuses with no argument, in PowerShell 7.7). The script has no hash
  written in: with no argument, or one that is not 40 lower-case hex digits, it prints one
  sentence and stops. Its overrides, for CP9 only, are `--source <dir>` (a source tree in
  place of the archive) and `--uv-archive <file> --uv-sha256 <hex>` (a uv archive and its
  checksum in place of the download); `-Source`, `-UvArchive` and `-UvSha256` in PowerShell.
  The script:
  1. makes a temporary directory, which it removes when it ends, whatever the outcome; one
     it can't make (a missing or unwritable `TMPDIR`, or `TEMP` on Windows) is one sentence,
     and nothing is run (CP9). `UV_CACHE_DIR` and `UV_PYTHON_INSTALL_DIR` point into it
     unless already set, so on a machine that sets neither nothing is left behind but the
     recording; one that sets
     either keeps its own cache or managed Pythons there, and what uv adds to them stays (CP9
     sets both, to the job's cache). The machine's other uv settings don't apply: no
     configuration file is read (`--no-config`), and every `UV_` variable but those two,
     `UV_PYTHON` (the interpreter, like the machine's own) and `UV_OFFLINE` (which only
     stops downloads) is unset for the run;
  2. **fetches a pinned uv**, never uv's installer script, and never a `uv` already on PATH:
     the release archive `https://github.com/astral-sh/uv/releases/download/<V>/uv-<target>`
     of version `<V>`, written in the script (`ci.yml`'s `UV_VERSION` when S4b-1r was
     written: 0.11.19), for one of four
     targets: `x86_64-unknown-linux-gnu`, `aarch64-unknown-linux-gnu` and
     `aarch64-apple-darwin` (`.tar.gz`, the binary at `uv-<target>/uv`), and
     `x86_64-pc-windows-msvc` (`.zip`, `uv.exe` at its root). It checks
     the archive's SHA-256 (`sha256sum`, `shasum -a 256`, or .NET's `SHA256` on Windows)
     against the value written in the script for that target, and unpacks it into the
     temporary directory. The `.ps1` uses .NET for the download, checksum and unzip, never
     a cmdlet from a module that loads on first use (`Get-FileHash`, `Expand-Archive`): one is
     missing when `PSModulePath` doesn't lead to Windows PowerShell's own modules, as when
     `pwsh` starts `powershell.exe`, and CP9 runs it with an empty `PSModulePath`. Another platform, or a checksum that differs, is one sentence, and nothing
     is run. The values written in S4b-1r, from uv's published `.sha256` files for 0.11.19
     (`record-capacity.yml` checks them against those files):

     | target | SHA-256 |
     |---|---|
     | `x86_64-unknown-linux-gnu` | `7035608168e106375b36d0c818d537a889c51a8625fe7f8f7cad5e62b947c368` |
     | `aarch64-unknown-linux-gnu` | `83b13ab184a45b7d9a3b0e4b10eaebd50ad41e66cb16dcce8e60aa7be13ae399` |
     | `aarch64-apple-darwin` | `d8f59c38e8c4168ee468d423cd63184be12fa6995a4283d41ee1a14d003c9453` |
     | `x86_64-pc-windows-msvc` | `1665fc8e37b5d70a134820d6d7891747471a2ac8bc940ee7af0b69fd03b28d61` |

  3. **fetches the source**, `https://github.com/thurlow-research/seriatim/archive/<sha>.tar.gz`
     (`.zip` on Windows), and unpacks it into the temporary directory, so `git` is not
     needed;
  4. **installs from the lock:** `uv sync --no-config --locked --no-build --no-dev --package
     seriatim-node --no-install-workspace --project <src>`. uv installs `seriatim-node`'s
     dependencies, and no others, from `uv.lock` with its hashes (`psutil` everywhere, the
     Metal binding on macOS by its marker), and `--locked` refuses a lock that doesn't match
     the `pyproject.toml` files. `--no-install-workspace` leaves `seriatim-node` itself
     unbuilt, and `--no-build` refuses any dependency that has no wheel for the machine, so
     no build backend runs: checked with uv 0.11.19, a `uv run` that installs the package
     fetches `hatchling` and its unpinned dependencies from PyPI with no hashes, and this
     command fetches neither. A `node/pyproject.toml` the lock no longer matches is refused
     by `--no-build` before `--locked` compares them (CP9), since `seriatim-node`'s version
     is dynamic and reading its metadata again would take a build. Python is the machine's own 3.12 or later, or a
     CPython uv downloads and checks against the checksum built into the pinned uv;
  5. **runs the tool** from the archive's source, `uv run --no-config --no-sync --project
     <src> python -P -m seriatim_node.capture --out <file>`, with `PYTHONPATH` set to
     `<src>/node`; `-P` keeps the current directory off `sys.path`, so a `seriatim_node` (or
     any module) where the line is pasted is never run in place of the source tree's. The
     tool records, sanitises, runs `check_sanitised` and writes `<file>`,
     `capacity-<platform>-<UTC time>-<process id>.json` in the current directory, only if it
     passes;
     the script prints its full path, the tool's summary, and the one next step: give this
     file to the dev session (below). The tool's own output (the sanitised file, the
     summary, its `written:` line) passes through, and the script ends with `Recorded:
     <path>` and `Give this file to the dev session.`

  S4b-1r's details: the `.sh` runs as one function with standard input from `/dev/null`, so
  it is read whole before it runs and nothing it starts reads the rest of the pipe it came
  from; it also traps `HUP`, so a closed terminal still removes its directory. Both scripts
  unset `UV_PROJECT_ENVIRONMENT` (with the other `UV_` variables, step 1) for their own
  run, so the environment is always the source tree's `.venv`; an unknown or extra
  argument, an override without its value or with an empty one, `--uv-archive` without
  `--uv-sha256` (or the reverse) and a `--source` that is not a directory are each one
  sentence before anything runs. PowerShell itself refuses an override given last with no
  value, in its own words, before the script runs, so nothing runs then either. The
  process id in the file's name keeps two runs in one second apart, and a name that already
  exists is refused rather than replaced; if the tool fails after writing the file, the
  script removes it and says so. The PowerShell script restores the environment variables
  it set. Each script removes its directory before it prints `Recorded:`, so that line
  means nothing of the run is left but the recording; a directory it can't remove is named
  in one sentence, `Recorded:` is not printed, and the exit code is then 1 (CP9). Windows
  can keep an executable such as `uv.exe` locked for a moment after its process ends, so
  the PowerShell script tries the removal again for 5 seconds before it gives up (CP9, on
  `windows`).

  The script does nothing else: no service is touched, no setting changed, no shell profile
  or PATH changed, nothing run as administrator. It stops with one plain sentence on any
  failure (no network, a checksum that differs, the lock refused, the tool's own error or
  its check's problems), and writes no partial file. What this runs on his machine, and what
  stays unchecked, is in §7's T14 edit (S4b-1r).
- **The Ollama service's name** is found by the tool, not asked of the maintainer, through
  `Host.find_ollama_service` (§2.4), recorded in `once` and replayed like the other calls:
  the platform's default if it runs; else the one service whose process tree holds an
  Ollama process, so a WinSW-wrapped service (Q20) matches. None or more than one → the
  lookup is recorded as not found, the tool reads the default's tree, which records `Ollama
  service not found`, and the summary says why (no service runs Ollama, or several do);
  `--service NAME` skips the lookup. On `darwin` there is no lookup (S4b-R8). **If an NVIDIA
  node runs Ollama as no service at all** (started by hand or at logon), its recording has no
  tree: its cases show the fallback, and every attribution case is derived (S4b-R13).
- **Handing the files over, privately.** Only a file that passed `check_sanitised` on its
  machine exists to hand over. The maintainer gives it to the dev session directly (in its
  session, or copied to the dev host), never through an issue, a pull request or another
  public channel. The copy is a step he chose for himself (#38, 7497166827); S4b-R13's
  one-command condition holds for everything else. The dev session runs `check_sanitised` on
  it again, reads it, and commits it as a fixture case with its hand-written `expected`, in
  S4b-2 or S4b-3, or after a hardware change in a PR of its own. The maintainer never edits
  or commits anything. If the second check, or the reading, finds anything unsanitised, the
  file is not committed, the tool and its check are fixed (with a CP5 case for what got
  through) and the recording is asked for again at the fix's merge commit. **Residual
  risk:** a form the sanitiser, the check and the reading all miss is committed, and is
  public in the repository's history from then on. The private hand-over removes the
  exposure before the reading; it doesn't make the reading complete.
- **Which machines.** Whichever nodes exist when a recording is wanted, each run by whoever
  can reach it: the dev session runs the line on hosts it can reach (one with no supported
  GPU records `none`), and asks the maintainer for each node it can't. Neither the scripts,
  the tool nor this TD names a machine; the request lists the nodes by role. **Each probe
  needs one recording of its kind,** once: S4b-2 an NVIDIA one, S4b-3 an Apple one and a
  `none` one. Its cases stay when that hardware leaves the fleet. If no node of a kind exists
  when its PR is due, that PR waits, and the series with it (S4b-3 needs S4b-2). Taking a
  probe out of S4b instead is not a step this plan provides: it is a new TD revision with a
  SPEC amendment (REQ-16 names the probes) and a new split of §9, ruled by the maintainer.
- **When hardware changes** (the maintainer's rule: machines and GPUs are swapped in and
  out at will, with nothing hard-coded). A node added to the fleet is recorded like any
  other; one removed leaves its fixture cases, which describe a shape, not a machine. Nothing
  in the sidecar names a GPU model, a vendor, a device count or a size outside the probe
  adapters (REQ-44, REQ-46; M16). **With the defaults** (`capacity_probe` `auto`, no
  `CUDA_VISIBLE_DEVICES`), `auto` chooses the probe at each measurement (§2.1) and each
  measurement reads the whole inventory again, so a GPU added or removed among the GPUs
  `nvidia-smi` lists shows in the first report measured after the change, with no setting
  changed; a cached report can describe a moment up to `timeout_s + 5` s past (Q5). Two
  cases differ:
  - **the first GPU on a host without `nvidia-smi`:** the report stays `none` until
    `nvidia-smi` is on the sidecar service's PATH, which can need the service restarted;
  - **the last GPU removed, `nvidia-smi` still installed:** the report is `unavailable`
    (`nvidia-smi listed no devices`, §2.2), not `none`, until the tool is removed.

  **A node with a hardware setting set** has it checked after a change:
  - a UUID entry whose GPU is gone reports `unavailable` (`CUDA_VISIBLE_DEVICES entry
    matches no device`), never a figure;
  - an index entry (with `PCI_BUS_ID`) can select another GPU once a GPU is added or
    removed on a lower bus, and then reports that GPU's figures with no error, as Ollama,
    which reads the same setting, uses it. So UUID entries are the form to use, and an index
    entry is re-checked after every change;
  - a pinned probe stays pinned: a pinned `nvidia-smi` whose tool is gone reports
    `unavailable` (`nvidia-smi not found`), and a pinned `none` keeps reporting `none` over
    a GPU added since.

  After a change the maintainer runs the same line on that node and hands the file over.
  From the file alone, the dev session (1) states the shape the node now has (platform,
  device count, whether a service runs Ollama) and whether the fixtures lack it, and (2)
  adds a fixture case if they do. Whether a service runs Ollama shows only in a recording
  with a lookup: a `none` recording (no `nvidia-smi`) and an Apple one make no lookup, nor
  does one made with `--service`, so for those the dev session asks the maintainer. The file shows the hardware, not the sidecar's settings:
  the tool reads its own shell's environment, and the sanitiser replaces UUIDs. A hardware
  setting is in the sidecar's configuration on the node, and whoever set it checks it
  against the new hardware, as the cases above say. No installer sets these settings
  today (REQ-57 and REQ-58 list none of them); if S5 or S6 is to, its TD adds that, with
  the SPEC change. Hardware no probe reads (a
  GPU of another vendor, off `darwin`) records as `none`, and the summary says no supported
  GPU tool was found; measuring it is a new probe, one module over `Host` and one row of the
  selection (§2.1), with its own recording, and no change to admission or routing.

### 2.8 Logging (REQ-22; Q17)

- **`event: capacity`**, written when the report's `source`, `basis`, `error`, `transition`
  or set of warnings changes from the previous measurement's (and for the first): `WARNING`
  for `unavailable` or `transition: true`, `INFO` otherwise. It carries `source`, `basis`,
  `error`, `warnings` and `usable_bytes`; no PIDs, paths or device names.
- **`event: capacity_tree_name`**, `INFO`, once per PID per process lifetime: a process row
  whose PID is in Ollama's tree and whose basename is not one of `OLLAMA_EXECUTABLES`
  (§2.2, Q20), with that basename only, in the field `basename`: no PID, no path. The
  sampler writes it from `Measured.unexpected_names` (§2.1), taking the basename itself.
- **A probe that raised:** `ERROR`, `event: capacity`, with the exception's type only, in
  the field `exception`, beside the line's usual fields (its `error` is `capacity probe
  failed: <type>`). It is written on every such measurement, not only on a change, since
  each is a fault; at most one per 5 s cache.
- The probe's commands, their `stderr`, and the `/api/ps` body are never logged; nor are
  device names, UUIDs, PIDs or paths, in any line (M14). `run` drops `stderr` (CP4) and
  `api_ps` answers with fixed errors (CP8), so neither reaches the sampler.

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
| an inventory query timed out at its own 2 s (not cut by the deadline) / exited non-zero | `nvidia-smi timed out` / `nvidia-smi exited <code>` |
| an inventory query refused: an abandoned child of an earlier `run` still lives (§2.4) | `an abandoned probe command is still running` |
| an inventory or process query malformed, or past `OUTPUT_CAP` | `malformed nvidia-smi output` |
| an inventory with no rows | `nvidia-smi listed no devices` |
| device lists or totals differ on every attempt | `inventory changed` |
| a `MIG-` entry in `CUDA_VISIBLE_DEVICES` | `MIG devices are not supported` |
| an entry matching no device | `CUDA_VISIBLE_DEVICES entry matches no device` |
| indices, and an inventory's `pci.bus_id` empty, bracketed or repeated | `pci.bus_id unknown or repeated: CUDA_VISIBLE_DEVICES indices cannot be mapped` |
| `hw.memsize` unreadable | `hw.memsize unreadable` |
| `hw.optional.arm64` unreadable (not missing) with Metal unreadable | `hw.optional.arm64 unreadable` |
| no raised wired limit and Metal unreadable | `no GPU budget: wired limit unset and Metal unreadable` |
| no attempt completed within the deadline (a command cut by it included); the measurement past `timeout_s + GRACE_S`; a thread still running | `capacity probe timed out` |
| an exception in the probe | `capacity probe failed: <type>` |

The warnings, each a fixed string: `CUDA_VISIBLE_DEVICES hides every GPU` (with `none`);
`attribution unavailable on device <index>: more than one visible device` (`free_only`);
`attribution cross-check failed` (Q18); `cgroup v1: re-parented runners are not found` (from
`Tree.warnings`);
`attribution unavailable: <tree error>`, for each of the tree's errors below.

The tree's errors (`Tree.error`, §2.4) are not a report's `error`: each makes attribution
unavailable on every device (the fallback of §2.2), and the report carries it in the warning
above:
- `Ollama service not found` (the service manager has no such service, or it is stopped);
- `Ollama's process tree is not readable` (`AccessDenied` anywhere in the tree);
- `service manager did not answer` (`systemctl` timed out at its own 2 s, or was refused);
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
| `capacity_probe` | `auto` (default), `nvidia-smi`, `apple-metal`, `none` or `cpu-only` (Q2, #313) |
| `capacity_probe_timeout_s` | float, `0 < t ≤ 30`, default 10: the whole measurement, retries included; each command also stops at 2 s (Q3) |
| `ollama_service` | the Ollama service's name, not beginning with `-`; default `seriatim-ollama` on Windows, `ollama.service` on Linux, `org.seriatim.ollama` on macOS, where only REQ-53's check reads it (Q8, §2.6) |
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

- **S4b-1a:**
  - **ADR-001 D7.** `psutil` (the service's process tree, REQ-16; the alternatives in Q15)
    and `pyobjc-framework-Metal` (macOS only, Q15), with the `pyobjc-core` and
    `pyobjc-framework-Cocoa` it brings, join the libraries; `types-psutil` joins the dev
    tools. A dependency is in force once it is locked, so its ADR text goes with the lock.
  - **ADR-001 §7, T14** (supply chain). Its scope gains the four new runtime packages, three
    of them macOS-only wheels, hash-locked in `uv.lock` like the rest and updated only by
    reviewed Dependabot PRs; its residual risk gains "native-code wheels run inside the
    sidecar's process on every node (`psutil`; PyObjC on macOS)".
  - **SPEC REQ-16, Apple, and §7.4** (Q15): REQ-16's "the optional
    `pyobjc-framework-Metal` dependency, which the macOS install script adds" becomes a
    dependency of every macOS install, and §7.4's "installs the `macos` extra" line goes. The
    lock makes it a dependency in S4b-1a, so the text changes with it (docs with the code).
  - **SPEC §7.9, pip-audit** (Q21): the job runs on `ubuntu`, `macos` and
    `windows`, because `pip-audit` skips a requirement whose marker doesn't match its
    runner, and S4b-1a's lock adds three `sys_platform == 'darwin'` packages.
- **S4b-1c:**
  - **SPEC §8.1, "Probe fixtures".** The capture tool and its fixed raw-call script (§2.7),
    its service lookup, `check_sanitised` run by the tool before it writes and again on
    every file handed over, the tree read in each sample, the sanitiser keeping only Ollama's executable names, the
    fixtures' layout as one file per group (Q14), and derived and trimmed cases marked as
    such (Q13, §2.1).
- **S4b-1r:**
  - **ADR-001 §7, T14** (supply chain), for what the recording line runs on the
    maintainer's machines, as his user: the recording script, fetched by its raw URL at
    `<sha>`; a uv release binary of the version the script pins, checked against the SHA-256 written
    in the script for its platform; the repository's archive at `<sha>`; a Python (the
    machine's own, or a CPython uv checks against the checksum built into it); and
    `seriatim-node`'s dependencies, installed from `uv.lock` with their hashes, with no build
    backend run (§2.7). Everything it runs is pinned, and all but the script and the archive
    is hashed. **Residual risk:** GitHub serving the script and the archive as the commit
    `<sha>` holds them; the commit is content-addressed, but the archive's bytes are made by
    GitHub and checked against no hash.
- **S4b-2:**
  - **SPEC REQ-16, NVIDIA.** The inventory query with `pci.bus_id` (Q12); bracketed values
    (Q12); "up to 3 times" read as three retries within the deadline (Q4); the last complete
    attempt deciding when none agreed (Q19), a check that fails on it reported as the
    fallback with a warning (Q18); an inventory with no rows; apps rows validated before the
    `CUDA_VISIBLE_DEVICES` filter; the tree read in each attempt, after the process query;
    the cross-check and `ollama_used ≤ min(used_A, used_B)` evaluated only on a device whose
    attribution is otherwise available (the tree read, the process query succeeded, the
    tree's rows numeric), so the cross-check sentence carries that guard, and a cross-check
    that fails makes the sample a failed check; a `size_vram` that
    is not a non-negative integer makes the `/api/ps` read count as failed; the names
    compared are the process rows' of tree PIDs, a bracketed name being unknown (Q20); a
    failed process query includes a timeout at its own 2 s and a refusal; a tree's error is
    reported as the warning `attribution unavailable: <error>`.
  - **SPEC REQ-16, "Which devices".** "So is an entry that matches nothing" becomes: an
    entry that matches nothing is found by the probe, which reports `unavailable` with
    `CUDA_VISIBLE_DEVICES entry matches no device` (Q10); load refuses only the forms.
    Tests: M1 to M8.
- **S4b-3:**
  - **SPEC REQ-16, Apple and `none`.** A failed `hw.optional.arm64` read (not a missing OID)
    with Metal unreadable is `unavailable`. The selection (Q2). Tests: M9 to M13, M15, M16,
    K-CAP1, CP6.
  - **SPEC §8.1, "each shape is recorded at more than one memory size"** becomes "each
    shape whose expected report carries a memory figure" (Q13's second part). M15 starts
    to check it here, so the text changes here.
- **S4b-4:**
  - **SPEC REQ-16.** "Until S4b" becomes history; the freshness rule as §2.1 gives it (Q5);
    the timeout as a setting bounding the whole measurement, with REQ-16's 2 s kept per
    command (Q3); the service managers built, and `SERIATIM_NODE_OLLAMA_SERVICE`'s macOS
    default kept for REQ-53 (Q8); no redaction of capacity (Q16). Tests: add CP1 to CP3.
  - **SPEC REQ-23.** The S4b settings of §6. `SERIATIM_NODE_CUDA_DEVICE_ORDER` is new (Q11).
  - **SPEC REQ-22.** The `capacity` lines (Q17), the name line from the process rows (Q20).
  - **SPEC REQ-5.** Capacity is not redacted for `infer` keys (Q16).
  - **SPEC REQ-53.** The local-only check also compares `CUDA_DEVICE_ORDER` (Q11) and the
    sidecar's `ollama_service` with the installed service's name. S5 and S6 build it.
  - **ADR-001 §7, T12** (information disclosure). Its mitigation gains "capacity is shown
    whole to every key (S4b-R16)", and its residual risk gains, as a risk the maintainer
    accepted: "an `infer` key can read a GPU's stable identifier (its UUID, with its model
    name) and, by polling status, watch other programs' GPU memory use on the node over
    time. Accepted for phase 1 (S4b-R16)." Status starts serving the report in S4b-4, so the
    row changes with it.
  - **TD-slice-4a:** ST4's row and §2.2's `staged_capacity` say "until S4b-4" (Appendix B).
- **S4b-5:**
  - **SPEC §8.3 "Models" and §10.** S4b-Q1, ruled (a) by S4b-R1, leaves §10 for §9's
    rulings: the PPE reports `source: none` from the real probes; P12 joins the suites and
    REQ-16's tests.
  - **ADR-001 §10, the S4b row.** Its tests become M1 to M17, K-CAP1, CP1 to CP9 and P12;
    M17, K-CAP1, CP1 to CP9 and P12 are this TD's additions (the row names K-CAP without an
    ID, and had no parser, settings, wiring, runner, real-host or PPE test).
  - **SPEC §9.** The rulings, as rows S4b-R1 to S4b-R21, in S4b's last code PR.

## 8. Tests to write (exact)

Every probe test (M1 to M13, M15) replays recorded fixtures through `ReplayHost` (§2.1), with
a fixed clock; M14, M16 and M17 need no fixture. So none needs a GPU, and each runs on all
three operating systems. A case whose output can't be a sanitised fixture (a malformed row,
a name holding a comma) is not committed: its row is written in the test and replayed
through a `ReplayHost` built there, and M15 checks only the committed files. Each fixture case's `expected`
report is written by hand (SPEC §8.1); the test compares the probe's whole report with it,
the context settings and `measured_at` aside.

| id | test | REQ |
|---|---|---|
| M1 | NVIDIA, one device, attribution available: an idle GPU (no process rows) → `free_plus_ollama`, `ollama_used_bytes` 0; Ollama's tree using memory → `usable = min(total, free + ollama_used)`; another process using memory → that memory stays out of `usable`; `free + ollama_used > total` (a derived case) → `usable_bytes` is `total_bytes`. Each shape at two memory sizes (Q13), so no size is special. Figures are MiB × 1 048 576 | 16 |
| M2 | NVIDIA, whose memory: a PID outside the tree with an Ollama executable name is not counted; a tree PID whose process row has another basename is counted, and returned once in `Measured.unexpected_names` (the line is M14's); one whose `process_name` is wholly bracketed (`[Insufficient Permissions]`) is counted and not returned (Q20, rows written in the test, S4b-2b); Windows full-path, mixed-case process names match by basename; a replayed tree holding a re-parented runner's PID counts its row (the tree's construction is CP7's); **a model loads during the measurement:** attempt 1's inventories differ, attempt 2's tree holds the new runner's PID and the process query its row → the runner's memory is credited to Ollama, `free_plus_ollama`, no warning, `attempts_used` 2 | 16, 22 |
| M3 | NVIDIA, attribution unavailable, one visible device: `used_memory` `[N/A]` with `/api/ps` read → `free_plus_ps`, `ollama_used = min(Σ size_vram, total − free)`; `Σ size_vram > total − free` → `ollama_used` is `total − free`; with `/api/ps` failing → `free_only`; mixed numeric and `[N/A]` rows of the tree on the device → the fallback, never the two figures added; `[Insufficient Permissions]` treated as `[N/A]` (Q12); **WDDM:** every tree row `[N/A]` and `Σ size_vram > 0` → `free_plus_ps` from the first attempt, no cross-check, no warning; `[N/A]` only on a row outside the tree, the tree's rows numeric → `free_plus_ollama`; `/api/ps` answering 200 with a model whose `size_vram` is missing, negative, a string, a float or a bool → the read counts as failed (`free_only`), never a negative or fractional credit, never `capacity probe failed`. Every case here has `attempts_used` 1 | 16 |
| M4 | NVIDIA, more than one device: every device listed in `index` order; the node's `usable_bytes` is the largest device's, and its `basis` that device's; a tie → the lowest index; `[N/A]` on two visible devices → each `free_only`, with a warning naming it; two visible devices, one with numeric tree rows and one with a tree row `[N/A]` → the first `free_plus_ollama`, the second `free_only` with its warning, the node's figure from the larger; `Σ size_vram > 0` with no tree row holding memory → no cross-check (it is one-device only), `attempts_used` 1 | 16 |
| M5 | NVIDIA, the process query: succeeded and empty → attribution available with 0; failed (non-zero exit; a timeout at its own 2 s; a refusal) → the fallback, and with `Σ size_vram > 0` on one device the fallback from the first attempt, no cross-check, `attempts_used` 1; cut by the deadline → the attempt is incomplete, never the fallback; a `gpu_uuid` not in the inventory → `unavailable`, `malformed nvidia-smi output`; a process row `parse_apps` refuses → the same (one case, its row written in the test). The row-level parsing (too few fields, a non-integer `pid`, an unbracketed non-integer or signed `used_memory`, a `process_name` holding a comma) is M17's | 16 |
| M6 | NVIDIA, the service tree (replayed `Tree`s; the real lookup is CP7's): the service not found → attribution unavailable (the fallback) with the warning `attribution unavailable: Ollama service not found`; `AccessDenied` on a descendant, `service manager did not answer` and the macOS `service lookup is not supported on this platform` → the same, each with its own error in the warning; each of these with `Σ size_vram > 0` → the fallback from the first attempt, no cross-check warning, `attempts_used` 1; a tree with the cgroup v1 warning → attribution available and the warning in the report; the cross-check (one device, attribution available, `Σ size_vram > 0`, no tree memory) failing on every attempt → the fallback with `attribution cross-check failed`, no `transition` (Q18), `attempts_used` 4; failing on attempt 1 and passing on 2 → attempt 2's report, `free_plus_ollama`, no warning | 16 |
| M7 | NVIDIA, consistency: A and B within 1 % → figures from B; figures differ once, then agree → the second attempt's report; differ on all 4 attempts → `min`/`max`, `free_only`, `transition: true`; `memory.used` inside 1 % and `memory.free` outside, and the reverse → each a retry; two devices, one agreeing and the other's figures differing on every attempt → every device `free_only`, `transition: true`; device lists or totals differing on attempt 1 and agreeing on 2 → attempt 2's report; differing on every attempt → `unavailable`, `inventory changed`; `ollama_used > min(used_A, used_B)` → retried; a 1 % boundary case each side; mixed sequences, the last complete attempt deciding (Q19): figures differ on attempts 1 to 3 and a check fails on 4 → the Q18 fallback; a check fails on 1 to 3 and figures differ on 4 → `transition: true`; figures differ on 1 to 3 and the lists differ on 4 → `inventory changed`; lists differ then figures differ on the last → `transition: true`; a fatal inventory exit on attempt 2 after a differing attempt 1 → `nvidia-smi exited <code>`; a deadline (injected clock) that ends after two attempts → the second attempt decides, and one that ends inside the first → `capacity probe timed out`; after a cut, no further call (the replay host sees none); an inventory cut by the deadline → `capacity probe timed out`, and one that runs out its own 2 s → `nvidia-smi timed out` | 16 |
| M8 | NVIDIA, `CUDA_VISIBLE_DEVICES`: full UUIDs select their devices (any case); indices with `PCI_BUS_ID` map through the bus-id order in a fixture whose `nvidia-smi` index order differs from it; an unmatched UUID or index → `unavailable`; a `MIG-` entry → `unavailable`, `MIG devices are not supported`; empty and `-1` → `none` with the warning, and `nvidia-smi` never run (the replay host sees no `run` call; selection's `which` is allowed); a multi-GPU fixture restricted to one device counts as one visible device for the fallback; a process on a hidden GPU (its `gpu_uuid` in the unfiltered inventory, outside the set) → the sample is not malformed, the row is dropped and counts nowhere; a `gpu_uuid` in neither → `malformed nvidia-smi output` | 16 |
| M9 | Apple, Metal readable: wired limit 0 → `recommended_working_set`; raised → `wired_limit`, `min(limit × MIB, hw.memsize)`, at a limit above and below `hw.memsize`; `wired_limit_mb` reported as read, and null when its read fails (not a probe failure) | 16 |
| M10 | Apple, Metal unreadable (each of: binding missing, import failing, no device): limit raised → `wired_limit`; unset → `unavailable` with no fraction-of-RAM figure; unified memory from `hw.optional.arm64 = 1`; `hw.optional.arm64 = 0` → `none`; `hw.optional.arm64` missing → `none`; its read failing otherwise → `unavailable`; `hasUnifiedMemory` false → `none`; `hw.memsize` unreadable → `unavailable` | 16 |
| M11 | Apple, pressure: 1, 2, 4 → `normal`, `warn`, `critical`; 0, 3 and 8 → null with `pressure_error`; a failed read → null with `pressure_error`; the rest of the report unchanged in each | 16 |
| M12 | Selection (Q2): `auto` on a `darwin` recording → the Apple probe; on `win32` and `linux` with `nvidia-smi` → NVIDIA, without → `none` (nothing run); pinned `nvidia-smi` without the tool → `unavailable`, `nvidia-smi not found`; pinned `none` or `cpu-only` → `none` with no call; `apple-metal` pinned on `linux` → the Apple probe, whose failed `sysctl`s give `unavailable` | 16 |
| M13 | Failures (`failure.json`): inventory non-zero exit, timeout, an inventory `parse_inventory` refuses (one case, its row written in the test), output past `OUTPUT_CAP`, no rows → `unavailable` with the fixed errors of §4, `usable_bytes` and `basis` null, no devices; the row-level parsing (field counts, integers, signs, `[N/A]`, figures above `memory.total`, repeats, a `name` holding a comma) is M17's; a refused inventory → `an abandoned probe command is still running`; a probe that raises → `capacity probe failed: <type>` and an `ERROR` line with the type only | 16, 22 |
| M14 | The sampler (fake measure, injected clocks): a second `get()` within 5 s returns the cached report without measuring, and one after 5 s measures, the age read from the monotonic clock (a wall clock stepped back or forward changes nothing); ten concurrent `get()`s start one measurement; a cancelled waiter doesn't stop it, and the next `get()` gets its result; a waiter that joins a running measurement late waits only until that measurement's give-up instant; an `unavailable` report is cached too; a measurement held past `timeout_s + GRACE_S` → `capacity probe timed out`, cached, and while its thread is still held a later `get()` answers the same at once and starts no thread; with its only waiter cancelled and the thread never returning, the first `get()` after the give-up instant answers `capacity probe timed out` at once; when a held thread finally returns, its late result is dropped (the cached `capacity probe timed out` stays until it ages out) and the next `get()` past the cache measures afresh; the thread is a daemon thread, and a result handed back after the loop has stopped or closed is dropped without blocking; `GRACE_S` is `KILL_WAIT_S + 0.5`; `last()` is None before the first measurement, and after the cache ages out returns the last report without measuring; the context settings appear in every report, null when unset; `measured_at` is the probe's `at` when set (a fake NVIDIA result whose `at` is earlier than the measurement's end reports `at`), else the end of the measurement. The logs: the `capacity` line once for an unchanged report, again on a change, `WARNING` for `unavailable` and for `transition: true`; `capacity_tree_name` once per PID of `unexpected_names`, with the basename only, taken by the sampler from a full path; a raising probe's `ERROR` line on every such measurement; a fake report full of PIDs, paths, device names and UUIDs leaves none of them in any line (`stderr` and the `/api/ps` body have no field in `Measured`: CP4 and CP8 check them) | 16, 22 |
| M15 | The fixtures themselves: every case of every fixture file (`nvidia_a1.json`, `nvidia_a2.json`, `nvidia_b.json`, `apple.json`, `none.json`, `failure.json`, and any a further split adds, §9) loads strictly; its replay makes no call without a recorded answer, uses its recorded attempts as a prefix of exactly `attempts_used` (unused attempts only after it, or none in a case marked `trimmed`), and takes every call of an attempt in §2.2's order, `service_tree` included; the committed fixtures are sanitised: `capture.check_sanitised` (§2.7, "Checking the sanitising") finds no problem in any case's `recorded`; each shape whose expected report carries a memory figure appears at two memory sizes (Q13, second part (a)); a derived case names the recording it came from and its edit (Q13) | 16 |
| M16 | No memory size in the probes or their defaults (REQ-44): an AST scan finds no integer of 1 MiB or more other than `MIB`'s own definition, counting both literals and constant expressions folded from literals alone (`1024 * 1024`, `1 << 20`, `2 ** 20`, `0x100000`); a size written through `MIB` (`1 * MIB`) passes. **What it scans:** `capacity.py`, `probe_raw.py`, `nvidia.py`, `apple.py` and `host.py` whole (from S4b-3), and in `config.py` (from S4b-4) only the S4b settings' fields, found by name (`capacity_probe`, `capacity_probe_timeout_s`, `ollama_service`, `cuda_visible_devices`, `cuda_device_order`, `ollama_context_length`, `ollama_kv_cache_type`, `ollama_flash_attention`, `probe_fixture`): their defaults and `Field` bounds. The rest of `config.py` is S1's to S4a's and not a capacity default (`max_body_bytes`'s `64 * 2**20`, the address constants such as `0xFE80 << 112`). The scan fails if a named field is missing, so a rename can't empty it. **Its limit:** a size computed from a non-constant name or read from a string (`int("1048576")`) is not seen; review covers those | 16, 44 |
| M17 | `probe_raw.py`, no probe involved: `parse_inventory` (field counts; a `name` holding commas; integers; a sign, `[N/A]` or `[Not Supported]` in a memory field, `memory.used` or `memory.free` above `memory.total`, a repeated UUID or index → `Malformed`; empty output → no rows); `parse_apps` (a `process_name` holding commas; a non-integer `pid`, an unbracketed non-integer or signed `used_memory`, too few fields → `Malformed`; any bracketed `used_memory` → unknown); `parse_visible`, the grammar of §2.6 at the function (each form CP1 lists, accepted and refused); `is_ollama` (each of `OLLAMA_EXECUTABLES`, as a Windows full path in mixed case and a POSIX path; `ollama-helper` and `ollama.exe.bak` refused); `default_service` on `win32`, `linux` and `darwin`; `check_service`'s refusals | 16 |
| K-CAP1 | The arithmetic of every report every M test produces (S4b-3), and of every status document of CP2 (added with CP2 in S4b-4): each device's `free_bytes` and `usable_bytes` at most its `total_bytes`; on NVIDIA the node's `usable_bytes` equals the largest device's, and its `basis` that device's, the lowest index on a tie. Every report validates against `Capacity` with `jsonschema`, its `allOf` branches included | 16 |
| CP1 | Config: each S4b setting's default (C1's dict gains them), `ollama_service`'s on each platform; `CUDA_VISIBLE_DEVICES` forms accepted (unset, empty, `-1`, UUIDs in either case, `MIG-` with a full UUID, indices with `PCI_BUS_ID`) and refused with exit 2 naming the variable (a UUID prefix, `MIG-GPU-…/0/0`, a negative or `+1` entry in a list, `00` and `01`, text, mixed indices and UUIDs, a repeat including `0,00` and one UUID in two cases, indices without `PCI_BUS_ID` or with `FASTEST_FIRST`); the other settings' bounds, `capacity_probe_timeout_s` among the float fields C9 checks; `ollama_service` beginning with `-` → exit 2 naming it; `SERIATIM_NODE_PROBE_FIXTURE` without `ALLOW_UNAUTHENTICATED` → exit 2 naming it, and `create_app` refuses it too | 16, 23 |
| CP2 | HTTP, `GET /seriatim/status` with a replayed sampler: `capacity` is the fixture's report, the same for an `infer` and an `admin` key (Q16), validated against `NodeStatus`; two requests within 5 s show the same `measured_at`; with the sampler held, status answers within `capacity_probe_timeout_s + GRACE_S` plus `TIMING_BOUND_S` with `capacity probe timed out`, and with Ollama stalled as well, within the larger bound, not the sum; health answers at once throughout and its reasons never change with capacity; a gated request is admitted while a measurement runs | 16, 17, 5 |
| CP3 | Process: a sidecar started with `SERIATIM_NODE_PROBE_FIXTURE` (test mode) reports the fixture's capacity in status; the harness's default fixture (`none.json`'s case) gives every process test a known report, so a development host with a GPU doesn't change R1 to R9; a fixture path that doesn't exist, and a file that isn't a valid recording → the sidecar starts and is healthy, and status reports `unavailable`, `capacity probe failed: ReplayError` | 16, 23 |
| CP4 | The real host on each OS of the test matrix, no probe involved: `which` of the test's Python returns an absolute path, `which` of a name found only in the current directory returns None; `run` drops the child's `stderr` (none of it in the `Ran`, M14's clause) and, with no time left, starts nothing; a child that closes its output and lives on is waited for the time left only, and after the kill for what is left of `KILL_WAIT_S`; a reader that can't start → the child killed and its pipe closed; `run` of a command that sleeps past its timeout returns `Ran(None, "")` within the timeout plus `KILL_WAIT_S` plus `TIMING_BOUND_S`, and the child is gone; `run` of a child that starts a grandchild holding the pipe and sleeping, then exits, returns within the same bound with both gone; `run` of a child writing 2 × `OUTPUT_CAP` returns `overflow=True` without holding more than the cap plus a chunk; `run` while an abandoned child lives (the test makes the kill a no-op, so a sleeping child outlives `KILL_WAIT_S` and is abandoned) → `Ran(None, "", refused=True)` at once and no process started (a `Popen` spy), and once that child exits `run` starts commands again; Metal is read and printed (`macos`), so its behaviour on the runner is on record; on `macos`, `sysctl("hw.memsize")` is a positive integer and an unknown OID is `SysctlMissing` | 16, 46 |
| CP5 | The capture tool (`seriatim_node.capture`, in `tests/node/test_seriatim_capture.py`, so the mutation gate runs it), no probe involved: `node/pyproject.toml`'s `seriatim-capture` names `seriatim_node.capture:main`; driven over a fake host, on each platform's script, it records the script's calls in order, `--attempts N` whole samples, each with its `service_tree`; `ReplayHost` serves the written recording's answers back, call for call, equal to the sanitised answers; names, UUIDs (fixed-width, valid past 10 devices), PIDs, bus ids (ordered past 10 devices), model names, paths and the settings are replaced consistently (tree membership and bus-id order survive); a GPU process that is not Ollama (`C:\Users\<name>\game.exe`, `/home/<name>/bin/render`) becomes `proc-<n>`, the same in every attempt, while `ollama.exe` and `ollama_llama_server` keep their names and case; a failed run's output is dropped; no original name other than Ollama's executables, and no UUID, user name or path, in any case, is left in the output; an unparseable successful output writes nothing. **The check:** `check_sanitised` finds no problem in the tool's output, and one problem naming its field for each unsanitised form put back one at a time (a real UUID, in a row and in `cuda_visible_devices`; a bus id, a device name, a model name, a PID, a path directory, a basename that is neither Ollama's nor `proc-<n>`, a failed run's `stdout`, an `ollama_service` or a lookup's `service` that is not `ollama-service`, a key outside Appendix A's shape); the tool with its sanitiser made to miss one form writes nothing, prints the problem and exits non-zero. **The lookup's use** (a fake `find_ollama_service`): with `--service`, no lookup and that service's tree; without, on `win32` and `linux`, one lookup before the first attempt, its service's tree read, and the summary naming it (default, or the only match); not found (no match; several) → each tree read is the default's, recorded as `Ollama service not found`, and the summary says which; on `darwin`, no lookup. **The summary**, on each platform's script: NVIDIA with two devices → the count, 2; `nvidia-smi` found and its inventory exiting non-zero, timing out, or refused → that failure, never a count; no `nvidia-smi` off `darwin` → no supported GPU tool found; `darwin` → Metal's answer, the arm64 and wired-limit reads, and no lookup line; with `--service`, no lookup line; the lookup's real service name appears in the summary and nowhere in the file | 16 |
| CP6 | The real probes on each OS of the test matrix: `auto` measures through `RealHost` and the report validates against `Capacity` (on a runner with no GPU: `none` on `ubuntu` and `windows`; `apple-metal` or `unavailable` on an Apple Silicon `macos` runner, and `none` also on an Intel one). The report, with its error, is written as the test's `capacity` property into the JUnit file CI uploads, since pytest keeps no output of a passing test, so Metal's behaviour under the runner is on record | 16, 46 |
| CP7 | `RealHost.service_tree`, no probe involved, over a fake `psutil`, fake `/proc` and `/sys/fs/cgroup` roots and a recording `run`, with each platform value on any OS: `win32` — the service found, missing, stopped (PID 0, and None); `linux` — `systemctl`'s argv puts `--` before the unit, its timeout is `min(2, timeout_s)`; `MainPID` 0 and a non-zero exit → `Ollama service not found`; `systemctl` timing out or refused → `service manager did not answer`; the unit's `cgroup.procs` adds a re-parented PID the children walk doesn't find, read under `unified/` on a hybrid host (no `cgroup.controllers` at the root); a `MainPID` or `cgroup.procs` entry past 30 digits is not a PID; no unified-hierarchy line (cgroup v1) → the tree without the cgroup's PIDs and `Tree.warnings` holding `cgroup v1: re-parented runners are not found`; a child raising `NoSuchProcess` during the walk is skipped; `AccessDenied` on a descendant → `Ollama's process tree is not readable`; `darwin` → `service lookup is not supported on this platform`. **`RealHost.find_ollama_service`**, over the same fakes: `win32` — the default running → `default`; the default missing, or stopped, and one service whose tree holds `ollama.exe` under a wrapper of another name (WinSW, Q20) → `only match`; a service whose own PID is the Ollama process → `only match`; a service whose PID can't be read (`AccessDenied` on a restricted service) is skipped, and the others still match; none → `no match`; two → `several match`; a process raising `NoSuchProcess` or `AccessDenied` while its parents are read is skipped; the enumeration itself failing → `no match`; `linux` — the default's `MainPID` not 0 → `default`; else one Ollama process whose unified cgroup line, under `/system.slice/`, ends in `<unit>.service` → that unit (a `/user.slice/` unit → `no match`); none, or two units → `no match`, `several match`; `darwin` → `not supported`, with no call to the fakes | 16 |
| CP8 | `RealHost.api_ps`, no probe involved, against a local server on loopback: a 200 → its models; nothing listening → `ollama unreachable`; a 500 → S4a's fixed error for it, its body nowhere in the answer (M14's clause); a body past `PS_BODY_CAP`, endless or one byte past it → `/api/ps response too large`, the endless one read no further than the cap plus a chunk (counted at `iter_raw`); no time left → `ollama unreachable` with no helper; the helper started before the lock is released; a body dripped a few bytes at a time, each inside the read timeout → `ollama unreachable` within the time left plus `TIMING_BOUND_S`, and within one read timeout after that the helper thread has ended and the server has seen the connection close; a second `api_ps` right after it gets its models; `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` set to an address where nothing listens → the read still reaches the server; a redirect → not followed; a `Content-Encoding` other than `identity` → unreadable, its body unread | 16 |
| CP9 | The recording scripts (`tests/tools/test_record_capacity.py`, in `test-linux` and `test`, on all three operating systems, **with no network**): the platform's script (`.sh` on `ubuntu` and `macos`, run as `sh -s -- <args> < record_capacity.sh`; `.ps1` on `windows`, run as `& ([scriptblock]::Create((Get-Content -Raw record_capacity.ps1))) <args>`, the pasted lines' forms without the fetch) is run with the checkout's `HEAD` hash, `--source` a copy of the checkout's tracked files (`git archive HEAD`), and `--uv-archive` an archive the test builds in the release's layout from the job's own `uv`, with its `--uv-sha256`; under `UV_OFFLINE=1`, `UV_CACHE_DIR` the job's cache (filled by its `uv sync --locked`), `UV_PYTHON` the test's interpreter and `HOME` (`USERPROFILE`) a temporary directory, so neither GitHub's archive nor a merge commit is needed, and no outside outage can fail it. It writes one `capacity-<platform>-*.json` in the current directory, which loads as a recording, in which `capture.check_sanitised` finds no problem, and which is what the platform's script records: on `ubuntu` and `windows` (no NVIDIA device), `once` holding only `which` with `nvidia-smi` not found and no attempts, the recording the probes read as `none`; on `macos`, `once` holding `metal` and the four `sysctl`s and no attempts, the recording the Apple probe reads as `apple-metal` or `unavailable` (CP6). It prints that file's path and the tool's summary, the next step, `Give this file to the dev session.`, and no `#38`; afterwards its temporary directory is gone and the home directory's profile files are unchanged. **Refusals,** each one sentence, a non-zero exit and no file: no hash, a hash of 39 digits, an upper-case hash, a hash with a trailing newline, an extra argument, an empty `--source` or `--uv-archive` (nothing fetched); a `--uv-sha256` that differs from the archive's (the archive's `uv`, here a fake that leaves a marker, never runs); a `--source` whose `uv.lock` doesn't match its `node/pyproject.toml` (uv refuses, by `--no-build` or `--locked`); a `--source` whose `uv.lock` gives a dependency no wheel (`--no-build` refuses, so nothing is built); a tool that exits non-zero after writing its file (the script removes the file and says so); `TMPDIR` (`TEMP` and `TMP` on Windows) naming a missing directory (`no temporary directory could be made`, and the directory is not made). **Cleanup that fails:** a file the script can't remove put in its temporary directory mid-run (in a directory without write permission, or on Windows held open by the test; skipped when run as root): a non-zero exit, a last line naming the directory (`could not be removed … remove it by hand.`), and no `Recorded:` or next step. A file held open until 2 seconds after the recording appears does not fail the run: exit 0, `Recorded:` printed, directory gone (only Windows refuses to remove an open file, so only there does this reach the retry). **Hostile surroundings,** each still one recording: a `seriatim_node` package in the current directory, which leaves a marker if it runs, never runs; `UV_FROZEN=1`, `UV_PROJECT_ENVIRONMENT` and a user `uv.toml` with `no-binary = true` don't apply; earlier recordings named for every second the run could take are left as they were. On `ubuntu` and `macos`, a `SIGHUP` to the script mid-run still removes its temporary directory. `shellcheck` passes on the `.sh`, run on `ubuntu`, where it is preinstalled (the test fails there in CI, never skips, if it is missing; on a developer's machine without it, it skips). **Not CP9's:** the archive URL and the real uv download. `.github/workflows/record-capacity.yml` runs the two pasted lines as written at the pull request's head commit (a pushed commit, unlike its merge commit), on the three operating systems, with the real download and the scripts' real checksums, and checks the scripts' four checksums against uv's published `.sha256` files. It runs only on a pull request that changes the scripts, `node/seriatim_node/` (`capture.py` and the modules it imports), either `pyproject.toml`, `uv.lock` or itself (a path filter), and on manual dispatch; it is not a required check and has no ID, since `td-test-ids` reads only the `test-linux` job's and the `ppe` job's JUnit | 16 |
| P12 | PPE: status through the sidecar with the `infer` key → `capacity` is `source: none`, `usable_bytes` and `basis` null, no devices, `default_num_ctx` 2048 (compose's value), `kv_cache_type` and `flash_attention` null; it validates against `NodeStatus`. **The cache:** P10 and P11 call status on the same node, so P12's first request may get their cached report: its `measured_at` is no earlier than 5 s (`max_age_s`) before the request was sent and no later than its response, each rounded outward to the millisecond. A second status is sent at once; its `measured_at` is the first's, or, only if the cache could have aged out in between (the first report at least 5 s old, less a 1 ms safety margin, when the second answers), later than the first's; cached or not, the second is inside its own request's window (#221) | 16, 17 |

### 8.1 Quality gates for this slice (CI output quoted in each PR)

- Every ID of TD-slice-1 to TD-slice-4a still passes. ST4's staged-capacity half is replaced by
  CP2 (Appendix B); its `admin_state` half stays until S4c.
- Combined line and branch coverage is at least 80 %.
- The mutation score on the changed files is at least 75 %, with every survivor explained.
  `nvidia.py`, `apple.py` and `capacity.py` are pure over the `Host` interface, and
  `probe_raw.py` is pure, so the ubuntu run can kill their mutants. `capture.py` is under
  `node/`, so the gate covers it too, and CP5, which drives it over a fake host, is the test
  that kills its mutants. `service_tree`'s
  branches for every platform run on ubuntu through CP7's injected `psutil` and roots;
  `run`'s, `sysctl`'s and `metal`'s Windows and macOS branches run there through fakes (a
  fake `kernel32`, `libc` and `Metal`); only `_kernel32()` itself is Windows-only, and each
  survivor is listed by line in S4b-1b's PR.
- `mypy --strict` passes on `node/seriatim_node`. `psutil` ships no types: `types-psutil`, a
  dev dependency pinned in the root `pyproject.toml` (S4b-1), gives them. PyObjC has no type
  stubs: `host.py` imports `Metal` by name (`importlib.import_module`), so the module is a
  `ModuleType` and needs no `type: ignore`. The Windows-only `ctypes.WinDLL` and
  `Popen._handle` each carry one `type: ignore` naming the reason.
- CP4, CP6, CP7 and CP9 pass on all three operating systems; `td-test-ids` reads the
  `test-linux` job's JUnit, and the `macos` and `windows` legs fail the `test` job on their own. If the `macos` runner's report is
  neither `apple-metal` nor `unavailable`, that is a finding recorded here before the assertion
  changes.

## 9. Delivery: the S4b PR series

| PR | Scope | IDs | Needs |
|---|---|---|---|
| S4b-1a | `capacity.py` (types, `Host`, recording and replay, the sampler; the selection's skeleton), `probe_raw.py` and `test_probe_raw.py` (M17), `test_capacity.py` (M14), `psutil` and `pyobjc-framework-Metal` in `node/pyproject.toml`, `types-psutil` in the root `pyproject.toml`, `uv.lock`, `security.yml` (Q21); ADR D7 and T14, SPEC §7.9 (Q21), and REQ-16's and §7.4's Metal text (Q15) (§7) | M14, M17 | this TD merged |
| S4b-1b | `host.py` (with `find_ollama_service`) and `test_host.py` (CP4, CP7, CP8); this TD (the details S4b-1b's and S4b-1c's code fixed, and this split) | CP4, CP7, CP8 | S4b-1a |
| S4b-1c | `capture.py` with `check_sanitised` and its console script `seriatim-capture` in `node/pyproject.toml`, and its test `test_seriatim_capture.py` (CP5); SPEC §8.1 (§7) | CP5 | S4b-1b |
| S4b-1r | `tools/record_capacity.sh`, `tools/record_capacity.ps1`, `tests/tools/test_record_capacity.py`, `.github/workflows/record-capacity.yml`; ADR T14 (§7); this TD (the scripts' pinned uv version and checksums) | CP9 | S4b-1c |
| — | **The recordings** (§2.7, "Recording on the nodes"; S4b-R13): the recording script at S4b-1r's merge commit is run on each node there is, by the dev session where it can reach the node and by the maintainer (one pasted line) where it can't; he hands each file, which passed `check_sanitised` on its machine, to the dev session privately; it runs `check_sanitised` again on every file, and commits them with S4b-2 and S4b-3. The same step repeats whenever a node's hardware changes (§2.7). No probe is needed to record: the tool parses and sanitises with `probe_raw`, which S4b-1 delivers | — | S4b-1r |
| S4b-2a-1 | `nvidia.py`'s sample, attribution through a tree that reads and the multi-device paths, reporting the first complete attempt; `tests/fixtures/probes/nvidia_a1.json`, `test_nvidia.py`; SPEC REQ-16's NVIDIA text for these (§7); this TD (the split, S4b-2a's details) | M1, M2 (but its two-attempt case), M3, M4 | S4b-1r, an NVIDIA recording |
| S4b-2a-2 | `nvidia.py`'s consistency check, its retries, the deadline's cuts and the Q18 and Q19 decisions; `tests/fixtures/probes/nvidia_a2.json`, `test_nvidia.py`; SPEC REQ-16's consistency text (§7) | M7, M2's two-attempt case | S4b-2a-1 |
| S4b-2b | `nvidia.py`'s process-query failures and fallback, tree errors, the cross-check and the `CUDA_VISIBLE_DEVICES` filter; `tests/fixtures/probes/nvidia_b.json`, `test_nvidia.py`; the rest of SPEC REQ-16's NVIDIA text (§7) | M5, M6, M8 | S4b-2a-2 |
| S4b-3 | `apple.py`, `apple.json`, `none.json`, `failure.json`, `test_apple.py`, the selection in `capacity.py`, `test_capacity.py`'s fixture and lint tests (M15, M16 over the five probe modules), `test_host.py`'s real-probe test (CP6); SPEC REQ-16's Apple and `none` text, §8.1's memory sizes (Q13) | M9–M13, M15, M16, K-CAP1 (the M reports), CP6 | S4b-1b, S4b-2b, an Apple recording and a `none` one |
| S4b-4 | the wiring: `status.py`, `app.py`, `config.py` and `.env.example`, the harness, `test_status.py`, `test_http_status.py` (CP2 and K-CAP1's status part), `test_config.py`, `test_process.py`, M16's scan extended to `config.py`'s S4b settings in `test_capacity.py`; the S4a tests of Appendix B; SPEC REQ-5, REQ-16, REQ-22, REQ-23, REQ-53; ADR T12; TD-slice-4a's ST4 (§7) | CP1–CP3, K-CAP1 (the status documents) | S4b-2b, S4b-3 |
| S4b-5 | the PPE (Q1): `compose.yaml`'s one variable, P12 in `test_sidecar.py`; SPEC §8.3, §9's rulings, §10's S4b-Q1; the ADR §10 row; `Enforced: yes`. Closes #38. **Done** | P12 | S4b-4 |

**Why this split.** mutmut mutates every changed Python file whole. `app.py` and `status.py`
change once, in S4b-4. The probes are new modules, mutated alone, and reviewed one after
the other: S4b-3 needs all of S4b-2 merged (S4b-2b, the last part), because its M15 replays the NVIDIA files' cases through
the NVIDIA probe and its CP6 runs `auto`, which selects that probe. `host.py` and
`probe_raw.py` sit in S4b-1 with the capture tool that uses them, so the tool can record
before any probe logic exists: it runs a fixed raw-call script per platform (§2.7), parses
and sanitises with `probe_raw`, and replay serves a case's attempts as recorded (§2.1), so a
recording doesn't depend on the probe that will read it. What needs a probe moves with the
probes: CP6 and M15 in S4b-3. CP4, CP5, CP7, CP8, CP9 and M17 test only the host, the tool, the scripts and the
raw calls. K-CAP1 is split by what it checks: the M reports in S4b-3, the status documents
with CP2 in S4b-4.

**No guard is needed.** No setting is accepted before the code that reads it (S4b-4), and
until S4b-4 status keeps S4a's staged report, which is still valid against the contract. No
PR reports a measured figure before the code that measures it is reviewed.

**The size gate.** Each PR stays within 15 files and 150 KB (`uv.lock` excluded). S4b-4
makes 14: `status.py`, `app.py`, `config.py`, `.env.example`, the harness, five test files
(`test_status.py`, `test_http_status.py`, `test_config.py` and `test_process.py`, which also
carry Appendix B's changed S4a tests, and `test_capacity.py` for M16's `config.py` part),
`SPEC.md`, the ADR (T12), `TD-slice-4a.md` and this TD. S4b-1 was one PR of 14 files, but
its measured diff was about 270 KB, so it is three, split by module (`uv.lock` is excluded
from every count); elsewhere in this TD, S4b-1 names the three together. **S4b-1a** makes 10: `capacity.py`, `probe_raw.py`, `test_capacity.py`,
`test_probe_raw.py`, the two `pyproject.toml` files, `security.yml`, `SPEC.md`, the ADR and
this TD (§9's split and its details). This TD's revision 5 is a docs PR of its own, #174,
which merges first and is S4b-1a's base, since with it S4b-1a measured 151.6 KB. **S4b-1b** makes 3: `host.py`, `test_host.py`
and this TD. **S4b-1c** makes 4: `capture.py`, `test_seriatim_capture.py`, the node's
`pyproject.toml` (`seriatim-capture`) and `SPEC.md`. They were one PR of 7 files until its
review's fixes took it to 159 KB; `host.py` imports nothing of `capture.py`'s, so the
split is by module. The split needs no new mechanism, unlike S4b-2's (below): no code is
half-written across it. S4b-1a's modules are whole and import nothing of S4b-1b's
(`capacity.py` imports `probe_raw` alone of the package, §2.1), so `tools/ci/mutation.py`
mutates each module in the PR that tests it; `host.py` and `capture.py` arrive whole with
all their tests, in S4b-1b and S4b-1c, each only adding to the PR before it. No setting, route or report reads
either before S4b-4, so neither PR changes what the sidecar does. S4b-1r makes 6: the two
scripts, `test_record_capacity.py`, `record-capacity.yml`, the ADR and this TD. The series
is ten PRs: S4b-1a, S4b-1b, S4b-1c, S4b-1r, S4b-2a-1, S4b-2a-2, S4b-2b and S4b-3 to S4b-5
(S4b-2 split twice, below), and one more for each further split. On bytes, the fixtures are the risk: S4b-2's NVIDIA
cases (one file per part: `nvidia_a1.json`, `nvidia_a2.json`, `nvidia_b.json`; Q14) and
S4b-3's three files, with two memory sizes per shape that has a figure. Each committed
case drops the recorded attempts its replay never reaches (`trimmed`, §2.1), which keeps a
case to its `attempts_used` samples. If S4b-3's fixtures still pass 100 KB, `failure.json`
moves to S4b-2b, whose NVIDIA failures it mostly holds. S4b-2 was planned as one PR with
one NVIDIA file; the NVIDIA cases with two memory sizes per shape were estimated at 155 to
185 KB, past the gate, so S4b-2 splits in two, each PR adding code together with every test that covers it, so `tools/ci/mutation.py`
mutates each part of `nvidia.py` in the PR that tests it:
- **S4b-2a:** `nvidia.py`'s sample (A, apps, `/api/ps`, B), attribution through a tree that
  reads, the multi-device paths, and the consistency check with its retry loop and the
  deadline; `nvidia_a.json` (split again, as `nvidia_a1.json` and `nvidia_a2.json`, below);
  M1 to M4 and M7. M2's two-attempt case (a model loaded
  mid-measurement) is here, since the retry loop is. Rough fixture bytes: 75 to 90 KB, most
  of it M7's multi-attempt cases, plus about 25 KB of `nvidia.py` and `test_nvidia.py`.
- **S4b-2b:** the process-query failures and the fallback (M5), the service-tree errors and
  the cross-check (M6), and the `CUDA_VISIBLE_DEVICES` filter (M8), each as code in
  `nvidia.py` with its cases in `nvidia_b.json`; with it `nvidia.py` is whole, and the
  settings stay unread until S4b-4 (no guard is needed, as above). Rough fixture bytes: 70
  to 90 KB, M6's four-attempt cross-check cases being the largest, plus about 20 KB of code
  and tests. **Measured:** about 114 KB in 5 files, its review's fixes included
  (`nvidia_b.json` 47,881 bytes: 29 cases, 34 recorded attempts), within the gate, so S4b-2b
  is one PR.

**S4b-3, measured:** about 114 KB in 10 files, its review's fixes included (`apple.json`
30,491 bytes, 37 cases; `none.json` 1,854, 3 cases; `failure.json` 7,829, 7 cases, no
recorded attempt past the first), within the gate; its fixtures, 40,174 bytes, are under the
100 KB at which `failure.json` would move, so S4b-3 is one PR and `failure.json` stays in
it.

Every NVIDIA file is loaded by M15. **If a half still passes the gate,** it splits again by test
group, each group's code with its tests and cases (M6 alone is the likeliest), decided from
the measured sizes once the recordings exist; each further split adds one PR and one fixture
file. The splits need no new mechanism: S4b-5 stays the last, and the design is unchanged.

**S4b-2a split again, measured.** Built whole, S4b-2a measured 169,575 bytes in 5 files,
its `nvidia_a.json` 127 KB (60 cases, 109 recorded attempts: M7's four-attempt cases at two
sizes are most of it). It is two PRs, split by test group, each with the code its tests
cover, so `tools/ci/mutation.py` mutates each part in the PR that tests it:
- **S4b-2a-1:** the sample, attribution through a tree that reads and the multi-device
  paths, with M1, M2 but its two-attempt case, M3 and M4 over `nvidia_a1.json`. The probe
  reports its first complete attempt, from inventory B, without comparing A and B, and a
  command's timeout is only the smaller of 2 s and what is left; no route reads it before
  S4b-4, so nothing reports that interim.
- **S4b-2a-2:** the consistency check, the retries, the deadline's cuts and the Q18 and
  Q19 decisions, with M7 and M2's two-attempt case (a model loaded mid-measurement, which
  needs the retry) over `nvidia_a2.json`.

## 10. Questions for the maintainer

Each has options and a recommendation (**R**). **Every question is ruled,** each with its R.
Under the maintainer's rule that a question with a clear best answer is decided without him,
the review proxy decided Q1 to Q12, Q13's second part, Q14, Q15 and Q17 to Q21 in its
comment on #38 (7492508863), about PR #170; the maintainer ruled Q13 (a) and Q16 (a) himself and overruled none of the others. Each ruling is
recorded as S4b-Rn for Qn, in the Ruling column. Q16 (a) is a risk he accepted (§7, T12);
Q13 (a) came with a condition on the recordings (its R, §2.7). SPEC §9's rows go in with
S4b-5, as S4a's went in with S4a-5.

| Q | Ruling | Question | Options | R |
|---|---|---|---|---|
| Q1 | S4b-R1: (a) | **SPEC S4b-Q1.** What capacity does the PPE report from S4b? A probe fixture needs test mode, which the PPE no longer runs in (S4a-R16) | (a) the real probes: the PPE's nodes have no GPU, so each reports `source: none`; (b) a probe fixture, which needs test mode; (c) accept `SERIATIM_NODE_PROBE_FIXTURE` outside test mode in the PPE only | **a.** Pros: no test mode, so the PPE stays a node as S4a-R16 ruled; it runs the probe selection a CPU-only host really runs, and P12 checks a configured setting end to end. Cons: the PPE never shows a GPU's figures; they stay with the recorded fixtures (M1 to M13) and CP2. (b) gives a GPU-shaped report end to end, but undoes S4a-R16's "as a node": with the flag, a non-loopback listen address is refused whatever the keys (S2-R2), so `node-a` goes back to loopback behind a forwarder (`fwd-a`), and the hourly test-mode `WARNING` returns (keys and the exposure check stay). (c) gives a GPU-shaped report with keys and the real check, but a production sidecar could then report a capacity it never measured, which REQ-16's "none is ever estimated or invented" forbids. **Risk** of (a): a fault only a GPU-shaped report shows (in the gateway's `/seriatim/nodes`, S8) reaches no end-to-end test; S10's two-node PPE can revisit it |
| Q2 | S4b-R2: (b) | Which probe runs on a host? REQ-16 names the probes and `none` but not how one is chosen | (a) by platform alone: macOS → Apple, elsewhere → NVIDIA if `nvidia-smi` is on PATH, else `none`; (b) as (a) by default (`auto`), plus a setting `SERIATIM_NODE_CAPACITY_PROBE` (`auto`, `nvidia-smi`, `apple-metal`, `none`) that pins one; a pinned probe that can't run is `unavailable` | **b.** With (a) alone, a GPU node whose service account's PATH lost `nvidia-smi` reports `none` ("no GPU"), which reads as a measurement and isn't one. Pinning lets S5's installer say "this is an NVIDIA node", so the same fault is `unavailable` with `nvidia-smi not found`. `auto` keeps REQ-44 (no hardware assumption in defaults). **Risk:** a setting more to get wrong; a wrong pin shows as `unavailable`, never as a figure |
| Q3 | S4b-R3: (d) | REQ-16's "times out (2 s)": per command or for the whole measurement, and fixed or a setting? One NVIDIA measurement is up to 4 attempts of 3 `nvidia-smi` runs and an `/api/ps` read | (a) a fixed 2 s for the whole measurement, retries included; (b) 2 s per command, the whole bounded only by the attempts (up to 24 s and more); (c) a setting, `SERIATIM_NODE_CAPACITY_PROBE_TIMEOUT_S`, `0 < t ≤ 30`, bounding the whole measurement, default 2 s; (d) as (c), default 10 s, and each command also stopped at REQ-16's 2 s | **d.** Status waits for the probe, so only a whole-measurement bound keeps status's time bounded and known (§2.5). But the deadline can't cut inside an attempt and still report: an attempt cut short is incomplete (§2.2), and with no complete attempt the report is `capacity probe timed out`. At about 0.7 s per `nvidia-smi` run, as some Windows drivers take, one attempt needs over 2 s, so under (a) or (c)'s 2 s default such a node **never completes an attempt** and always reports `capacity probe timed out`. 10 s holds four such attempts (about 9 s), and the per-command 2 s keeps REQ-16's figure where it is meant, so one hung `nvidia-smi` is `nvidia-smi timed out` after 2 s, not a silent wait. A setting follows S4a-R4's precedent for Windows' slow probes. **Risk** of (d): on a slow node whose attempts keep disagreeing, or one whose probe stalls in a call no timeout reaches (Q6), status takes up to 11.5 s (`timeout_s + GRACE_S`, §2.1), at most once per 5 s cache (every report, a timeout included, is cached), and the gateway's status poll (S8) must allow it; a fast node is unaffected, since the deadline only bounds retries. (c) keeps status within 3.5 s but leaves a slow node `unavailable` until its operator raises the setting |
| Q4 | S4b-R4: (a) | REQ-16's "the probe retries, up to 3 times": three attempts in all, or three retries after the first? | (a) three retries: at most 4 attempts, within the deadline; (b) three attempts in all | **a.** It is the plain reading of "retries … up to 3 times", and the deadline (Q3) bounds the cost either way. The SPEC text is made explicit in S4b-2 |
| Q5 | S4b-R5: (a) | How is REQ-16's "measures again on each status request, caching for at most 5 s" built? | (a) on demand: a cache of at most 5 s from the end of the measurement, one measurement at a time shared by concurrent requests, failures cached too; (b) a background sampler every 5 s whatever the requests; (c) as (a), but a failure is not cached, so the next request measures again | **a.** It is REQ-16's rule, measures only when someone asks, and bounds the node to one measurement per 5 s (up to 12 `nvidia-smi` runs) however hard status is polled. (b) runs the tools for ever on an idle node. (c) lets a failing node run its probe on every poll, which is when it is slowest. **For S4d:** its metrics can call `get()`, which measures at most once per 5 s whoever asks, or `last()`, which never measures but is None until the first status request and goes stale when nobody polls status (§2.1); S4d's TD chooses, and nothing in S4b depends on which. **Risk:** when the last complete attempt is followed by a retry the deadline cuts, the reported figures are up to `timeout_s` old when the 5 s cache starts, so a report can describe a moment up to `timeout_s + 5` s past; `measured_at` gives that moment (§2.1), so a reader can see the age |
| Q6 | S4b-R6: (a) | How does the probe run without blocking the event loop? | (a) synchronous probe code in a daemon thread per measurement, with `host.run`'s bounded `Popen` (§2.4) and a synchronous `httpx.Client` of its own for `/api/ps`; (b) async probes: `anyio.run_process` and the status client | **a.** Asyncio's subprocess support depends on the loop: on Windows a selector loop has none, and the sidecar must not depend on which loop uvicorn picks. `psutil`, `sysctl` and Metal are blocking calls anyway. Synchronous probes are simple to replay and to mutate. Its own client keeps the probe off the status, health and ungated pools (TD-slice-4a §2.3's reasons). The daemon thread and its hand-back follow #159 and #164. **Risk:** a call that never returns (a Metal call, or an in-process read of a process in uninterruptible sleep) pins the measurement's thread for good; the sampler then answers `capacity probe timed out` at once, starts no other thread, and stays so until the sidecar restarts (§2.1). A child process no kill reaches is abandoned by `run` instead (§2.4), costing one stuck process and its reader thread, not the measurement. (b) has the same limits for Metal and `psutil`, which have no async form |
| Q7 | S4b-R7: (a) | Does the NVIDIA probe read `/api/ps` itself, or reuse the read status already makes? | (a) its own read, at step 3 of each attempt; (b) status's read, passed in | **a.** REQ-16 orders the steps (A, processes, `/api/ps`, B) so the consistency check brackets `/api/ps`; status's read happens at another moment, and the sampler's cached report would otherwise mix two moments. The cost is one more loopback read per measurement, at most one per 5 s |
| Q8 | S4b-R8: (a) | Which service managers does S4b's process-tree lookup support? REQ-16 names three, but only the NVIDIA probe reads the tree, and NVIDIA nodes are Windows or Linux | (a) the Service Control Manager and systemd; launchd not built; `SERIATIM_NODE_OLLAMA_SERVICE` keeps REQ-16's macOS default `org.seriatim.ollama`, read by no probe, only by REQ-53's check; (b) all three, as REQ-16 lists | **a.** No supported Mac has an NVIDIA GPU, and the Apple probe never attributes (REQ-16, "The limitation"), so launchd code would have no caller and no test that means anything. **Consequence for the default:** revision 1 set the macOS default to `ollama.service` and proposed dropping the macOS default from REQ-16. S6 installs the launchd label `org.seriatim.ollama` (SPEC §7.4), and REQ-53's local-only check compares the sidecar's `ollama_service` with the installed service's name, so that default would fail the check on every Mac. The macOS default is therefore `org.seriatim.ollama` (§2.6, §6). **Risk:** a Linux NVIDIA node is supported by the probe but has no install script (S5 is Windows, S6 macOS); its systemd lookup is tested by CP7 over a fake `psutil`, `/proc` and `/sys/fs/cgroup`, and the probe by replayed trees (M2, M6), but no CI host runs a real systemd unit for Ollama; a setting on macOS that no probe reads can drift unnoticed until S6's check |
| Q9 | S4b-R9: (a) | Where does S4b's code live? | (a) five new modules: `capacity.py` (interface, sampler), `probe_raw.py` (the query argv, the parsers, the settings' grammar and the service default; standard library only), `nvidia.py`, `apple.py`, `host.py` (all OS calls); (b) one `capacity.py`; (c) a `seriatim_node/capacity/` package | **a.** The probes stay pure and fast to mutate, and every OS call sits in one small module whose unkillable survivors are easy to list. `probe_raw.py` is separate so that the capture tool can parse and sanitise in S4b-1, before any probe, and `config.py` can import the grammar without importing `app` (§2.1, "Imports"). (b) makes one large module mutmut rescores whole on every change. (c) works, but `[tool.mutmut]`'s `only_mutate = ["seriatim_node/*"]` and the import layout assume flat modules |
| Q10 | S4b-R10: (a) | When is `SERIATIM_NODE_CUDA_VISIBLE_DEVICES` checked? REQ-16 calls bad forms "configuration errors", but an entry that matches nothing can only be found by the probe | (a) its form at load (exit 2, REQ-23's rule), and what needs the hardware (an unmatched entry, a `MIG-` entry) at probe time (`unavailable`); (b) everything at probe time: never an exit, always `unavailable` with an error | **a.** REQ-23 stops startup on a value out of range, and a mistyped setting is caught at install, when S5's installer starts the sidecar. **Risk:** an information-only setting can then stop the gate from starting; (b) avoids that, at the cost of a fault that only shows as `unavailable` in `/seriatim/nodes` |
| Q11 | S4b-R11: (a) | Indices in `CUDA_VISIBLE_DEVICES` are accepted "only if the Ollama service also sets `CUDA_DEVICE_ORDER=PCI_BUS_ID`" (REQ-16), but the sidecar can't read the service's environment, and the ADR row wants tests "with and without `PCI_BUS_ID`" | (a) a sidecar copy, `SERIATIM_NODE_CUDA_DEVICE_ORDER`, like the other copies, checked against the service by REQ-53; indices without `PCI_BUS_ID` in it → exit 2; (b) no copy: indices are always mapped by bus id, and only REQ-53 checks the service | **a.** The rule becomes something the sidecar enforces and CP1 tests, and REQ-53 already compares copies of the service's settings. (b) relies on S5's check alone, and its "without `PCI_BUS_ID`" case has nothing to test in S4b |
| Q12 | S4b-R12: (a) | Two NVIDIA parsing details REQ-16 leaves open: where the bus id comes from, and what bracketed values other than `[N/A]` mean | (a) `pci.bus_id` appended to both inventory queries; any bracketed `used_memory` (`[N/A]`, `[Insufficient Permissions]`, `[Not Supported]`) is unknown, and any bracketed inventory memory field is malformed; (b) a separate bus-id query, only when indices are used; only `[N/A]` is unknown, other bracketed values are malformed | **a.** One query keeps the bus ids in the same sample as the inventory, with no fourth command to time out. Every bracketed value says "no figure", so treating them alike keeps attribution's fallback, rather than discarding the sample on a driver's wording |
| Q13 | S4b-R13: (a), on a condition; second part (a) | Where do the fixtures come from? SPEC §8.1: "recorded from real tools, then sanitised", but no node can produce some shapes (two devices, MIG, a transition, a failure, a second memory size) | (a) recorded with the capture tool (`seriatim-capture`, §2.7) on real nodes for every shape the fleet has; the others **derived** from a recording by a stated edit, each case naming its source and its edit (M15); (b) everything hand-written; (c) wait for hardware that shows every shape | **a.** Real output where it exists (formats, spacing, Windows paths, real figures), and honest provenance where it can't. (b) loses the real formats §8.1 asks for; (c) blocks S4b indefinitely. **Cost:** a recording step by the maintainer between S4b-1r and S4b-2 (§9), and again after any hardware change, with the tool's fixed scripts, which need no probe (§2.7) **Second part.** SPEC §8.1 says "each shape is recorded at more than one memory size, so no size is special". Which shapes? (a) each shape whose expected report carries a memory figure (the NVIDIA and Apple reports, not `none` or `unavailable`); (b) only the shapes of M1, M9 and M10, as revision 2 had it; (c) every shape, failures included. **R: a.** A `none` or `unavailable` report has no figure, so a second size can't show that a size is special there, and (c) doubles `failure.json` for nothing; (b) leaves M3 to M8's arithmetic at one size each, where a size-dependent branch could hide. §8.1's sentence is narrowed in S4b-3, when M15 starts to check it (§7). **Cost** of (a): more fixture bytes in S4b-2 and S4b-3; `nvidia.json` alone is estimated at 155 to 185 KB, which would split S4b-2 into two PRs (§9). **S4b-R13's condition:** a recording costs the maintainer one command per machine and nothing else. So the tool ships in the node package (`seriatim_node/capture.py`, console script `seriatim-capture`), and he runs `curl … record_capacity.sh | sh -s -- <sha>` (or the PowerShell line), `<sha>` S4b-1r's merge commit, a script that fetches a pinned, checksum-checked uv and runs the tool from that commit's archive with `uv.lock`'s hashes, on each node the dev session can't reach. The tool writes a file only if `check_sanitised` passes on it there; he hands each file to the dev session privately, which runs `check_sanitised` again, reads it and commits it (an unsanitised file is not committed, and the tool is fixed). The step repeats whenever a node's hardware changes, and nothing names a machine or a GPU (§2.7). The script does the prerequisites: uv is fetched, `git` is not needed, and the tool finds the Ollama service itself (§2.7, §9) |
| Q14 | S4b-R14: (a) | SPEC §8.1 asks for "one directory per shape" under `tests/fixtures/probes/`; about 30 cases as files would exceed the 15-file gate on their own | (a) one JSON file per group (`nvidia.json`, `apple.json`, `none.json`, `failure.json`; as S4b-2 split, §9, `nvidia.json` is `nvidia_a1.json`, `nvidia_a2.json` and `nvidia_b.json`, one per part), each a map of named cases (Appendix A); (b) a file per case, in directories, shipped in PRs of their own | **a.** The groups are §8.1's directories, the cases its shapes, and each probe PR stays within the gate. (b) adds fixture-only PRs a reviewer can't check against the code that reads them |
| Q15 | S4b-R15: (a) | How are the two new dependencies added? REQ-16 names `psutil`; SPEC §7.4 has `pyobjc-framework-Metal` as an optional `macos` extra the installer adds | (a) `psutil` pinned and hash-locked for every platform; `pyobjc-framework-Metal` as a dependency with the marker `sys_platform == 'darwin'`, so every macOS install has it; it brings `pyobjc-core` and `pyobjc-framework-Cocoa`, locked the same way; (b) `psutil` as (a), Metal as the `macos` extra, per §7.4; (c) no `psutil`: our own process-tree code per OS. Under each, `types-psutil` (or nothing, under (c)) joins the root's `dev` group, since `psutil` ships no types and `mypy --strict` needs them | **a.** An extra the installer forgets degrades every Mac to "Metal can't be read" (`wired_limit` or `unavailable`) without an error, and CI's `macos` leg would only test the real Metal path if it remembered the extra too. The marker keeps it off Linux and Windows. (c) is `psutil`'s code, ours to maintain, with Windows branches ubuntu's mutation run can't kill (S4a-R1's reasoning). **Docs with the code:** Metal is a dependency from S4b-1's lock, so SPEC REQ-16's "optional … dependency, which the macOS install script adds" and §7.4's "installs the `macos` extra" change in S4b-1 (§7), not later. **Risk:** PyObjC adds three macOS-only wheels with native code to the lock, and `psutil` one on every platform (T14). Dependabot's weekly `uv` updates move all four, since they read `uv.lock` whole. But the `pip-audit` job runs on `ubuntu-latest` only (security.yml:59), and it skips a requirement whose marker is false there: `uv export` keeps the three packages with `; sys_platform == 'darwin'`, and pip-audit's requirement source drops them on evaluating the marker (checked against pip-audit 2.10's `requirement.py`). So no gate audits them for known vulnerabilities; the same already holds for `colorama` on Windows. Q21 settles it |
| Q16 | S4b-R16: (a) | Is `capacity` redacted for `infer` keys? REQ-5 redacts holders and the admin reason, and says nothing of capacity; a device's `uuid` and `name` identify hardware, and its `used_bytes` shows memory every program uses | (a) no: the whole report for every key; (b) `uuid` and `name` null for `infer` keys; (c) `infer` keys see the node's figures only (`source`, `usable_bytes`, `basis`, the context settings, `measured_at`) and no per-device figures | **a.** The report is information for operators, the gateway reads it with the node's admin key anyway (REQ-5), and a GPU's model name and UUID give an `infer` holder nothing to act on. No contract change. **Cons and risk:** an `infer` key sees each GPU's UUID (a stable hardware identifier) and, per device, `used_bytes` and `free_bytes`, which include memory other programs on the node use: by polling status, a key holder can watch other programs' GPU use over time. The maintainer accepted this risk for phase 1 (S4b-R16), and T12's residual risk records it (§7, S4b-4). **Rejected:** the redactions (b), which hid the identifiers only, and (c), which hid the per-device figures too; each was a contract change |
| Q17 | S4b-R17: (a), (a) | How does the sidecar log capacity, and how does it read `sysctl`? | Logging: (a) an `event: capacity` line on change only, `WARNING` for `unavailable` or a transition, plus a once-per-PID line for an unexpected name in the tree; (b) a line per measurement at `DEBUG`; (c) none. `sysctl`: (a) `sysctlbyname` through `ctypes`, an unknown OID as `ENOENT`; (b) the `sysctl -n` command, an unknown OID from its error text | **a, a.** On change only, a healthy node writes one line, as S4a-R10 did for the exposure check, and a failing one says so once per change rather than every 5 s of polling. REQ-16 requires the name line. `ctypes` gives the errno, where `sysctl`'s error text varies by macOS version, and spawns no process for the four reads each measurement makes |
| Q18 | S4b-R18: (a) | REQ-16 counts a failed cross-check (`size_vram` with no tree memory; `ollama_used` above `used`) as a transition, but the contract's `transition` means "inventories disagreed on every retry". What is reported when the check fails on every attempt while the inventories agree? | (a) the last attempt with attribution unavailable (the fallback: `free_plus_ps` on one device, `free_only` on several), the warning `attribution cross-check failed`, `transition` unset; (b) the transition rule: `min`/`max`, `free_only`, `transition: true`; (c) `unavailable` | **a.** The inventories agree, so their figures are sound; only attribution is in doubt, and the fallback is REQ-16's own answer to doubtful attribution. (b) misreports a stable sample as a transition; (c) throws a sound measurement away **Risk** of (a): a check that fails on every attempt can mean that `/api/ps` or the tree is wrong (a wrong `SERIATIM_NODE_OLLAMA_SERVICE`, say), not the attribution alone; the fallback then credits `min(Σ size_vram, total − free)`, which may include another program's memory, so `usable_bytes` can be too high by that much. REQ-16 prescribes that fallback; the warning `attribution cross-check failed` tells the operator to look |
| Q19 | S4b-R19: (a) | REQ-16 says what is reported when the figures differ on every attempt, or a check fails on every attempt, but not when no attempt agreed and the outcomes are mixed: figures differ on some attempts and a check fails on others, or figures differ and then the device lists differ on the last | (a) the last complete attempt decides: its outcome picks the rule (lists differ → `inventory changed`; figures differ → the transition rule; check failed → Q18's fallback), from that attempt's figures; (b) the worst outcome over all complete attempts decides, in the order lists differ, figures differ, check failed, with the last attempt's figures; (c) any mixture is `unavailable`, `inventory changed` | **a.** The last attempt is the newest view of the device, and the reported figures already come from it (inventory B); it needs no memory of earlier attempts, and each mixture has one defined answer (§2.2, M7). (b) lets one early hot-plug blip turn a later stable sample into `inventory changed`. (c) throws away a measurement every time the load shifts during a retry. **Risk:** with (a), lists that differ only on the last attempt give `inventory changed` even if the three before only had figures differing; the next measurement, 5 s later, retries |
| Q20 | S4b-R20: (a) | Which names does REQ-16's name cross-check compare? "A PID in the tree whose basename is not one of Ollama's executables is logged", but on Windows the service's main PID is the WinSW wrapper (SPEC §7.3), and the tree holds other helpers that never touch the GPU | (a) the process rows' `process_name` for tree PIDs that have a row in the process query: the processes whose memory is credited to Ollama; `Tree` holds PIDs only, and `Measured.unexpected_names` carries `(pid, basename)` to the sampler, which logs; (b) every tree PID's own name (`psutil`'s `Process.name()`), as REQ-16 reads, with the wrapper's name added to the expected ones; `Tree.names` carries them, and the sanitiser maps them as it maps the rows' | **a.** The check exists to catch memory credited to a process that isn't Ollama, and only processes with a GPU row are credited. (b) logs the wrapper on every Windows node unless its name is listed, and the wrapper's executable name is the install script's choice (WinSW is usually renamed after its service), so the list would track S5's choices; it also puts every tree process's name into the fixtures. REQ-16's sentence changes in S4b-2 (§7). **Risk** of (a): a non-Ollama process in the tree that holds no GPU memory is never named; it costs nothing, since nothing of it is credited. **Decided by S4b-2b, proposed for the maintainer's confirmation:** on a non-admin Windows node `nvidia-smi` prints `[Insufficient Permissions]` for `process_name` as well as for `used_memory`, so a wholly bracketed `process_name` counts as unknown, not as an unexpected name, and is not logged; its row is still counted by the tree's rule (§2.2, S4b-2b's details). A replay can't show it: the capture tool's sanitiser maps a bracketed name, as any basename not Ollama's, to `proc-<n>`, and `check_sanitised` accepts no other, so `nvidia_a1.json`'s `insufficient-permissions` cases hold `proc-0`; M2 tests the rule with rows written in the test. Keeping a bracketed name as recorded would be a change to `capture.py`, which S4b-2b leaves to the maintainer |
| Q21 | S4b-R21: (a) | How are the platform-marked wheels audited? `pip-audit` runs on `ubuntu-latest` only and skips a requirement whose marker is false there, so S4b-1's three `sys_platform == 'darwin'` packages (and `colorama` on Windows, already) are never audited (Q15) | (a) the `pip-audit` job runs on `ubuntu`, `macos` and `windows`, each auditing the export as its own platform installs it; (b) one `ubuntu` run on an export with the platform markers removed, so every locked package is audited; (c) accept the gap: Dependabot's updates move the packages, and a known vulnerability reaches us only through its update or an advisory read by hand | **a.** Each leg audits exactly what that platform installs, with no rewriting of the export; the `security` roll-up waits for all three. (b) is one job, but a script rewrites the requirements file, and two pins of one package under different markers would then collide (pip-audit refuses a repeated requirement). (c) leaves native code in the sidecar's process on every Mac unaudited. **Cost** of (a): two more jobs per PR, the `macos` one at the higher runner rate; `security.yml` and SPEC §7.9's pip-audit text change in S4b-1, with the lock that adds the packages (§7, §9) |

## Appendix A — Data shapes

A fixture file (`nvidia_a1.json`, shortened): one case, its recording and its hand-written
expectation.

```json
{"schema": 1,
 "cases": {
  "one-device-tree-using-memory-24g": {
   "derived": null,
   "attempts_used": 1,
   "trimmed": true,
   "recorded": {
    "platform": "win32",
    "settings": {"cuda_visible_devices": null, "cuda_device_order": null,
                 "ollama_service": "ollama-service"},
    "once": {
     "which": {"nvidia-smi": "C:\\placeholder\\nvidia-smi.exe"}},
    "attempts": [
     {"inventory_a": {"exit_code": 0, "overflow": false, "refused": false,
                      "stdout": "0, GPU-00000000-0000-0000-0000-000000000000, gpu-0, 24576, 9000, 15576, 00000000:00:00.0\n"},
      "apps": {"exit_code": 0, "overflow": false, "refused": false,
               "stdout": "GPU-00000000-0000-0000-0000-000000000000, 102, C:\\placeholder\\ollama.exe, 8200\n"},
      "service_tree": {"pids": [101, 102], "error": null, "warnings": []},
      "api_ps": {"models": [{"name": "model-0", "size": 9000000000, "size_vram": 8598323200}],
                 "error": null},
      "inventory_b": {"exit_code": 0, "overflow": false, "refused": false,
                      "stdout": "0, GPU-00000000-0000-0000-0000-000000000000, gpu-0, 24576, 9010, 15566, 00000000:00:00.0\n"}}]}},
   "expected": {
    "source": "nvidia-smi", "usable_bytes": 24920457216, "basis": "free_plus_ollama",
    "devices": [{"index": 0, "uuid": "GPU-00000000-0000-0000-0000-000000000000", "name": "gpu-0",
                 "total_bytes": 25769803776, "used_bytes": 9447669760, "free_bytes": 16322134016,
                 "ollama_used_bytes": 8598323200, "usable_bytes": 24920457216,
                 "basis": "free_plus_ollama"}]}}}}
```

(A case derived from a recording by an edit (Q13) has `"derived": {"from":
"capacity-win32-….json", "edit": "…"}`: the handed-over file's name, which names no machine,
and the edit in words; a case as recorded has `"derived": null`. A shape whose expected
report carries a memory figure is two cases, `<shape>-24g` and `<shape>-48g` say, the suffix
the first device's size in GB, which M15 pairs; a case with no suffix has no figure.)

(The figures above illustrate the layout only; the real cases come from recordings, Q13. The
`expected` of a real case is checked by hand against its raw figures, as §8.1 asks. The keys
are §2.1's kinds: `once` holds `which`, `sysctl` (keyed by OID name) and `metal`; each
attempt holds `inventory_a`, `apps`, `service_tree`, `api_ps` and `inventory_b`. A raw
recording holds `--attempts` attempts; this case's first agrees, so `attempts_used` is 1, and
the case is `trimmed` to it. A recording on an NVIDIA node also holds, in `once`, the capture
tool's lookup, `"find_ollama_service": {"service": "ollama-service", "reason": "default"}`
(`service` null when the reason is `no match` or `several match`), which no probe reads. An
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
  report), or go through the route with the harness's replayed `none` case. What each checks
  is unchanged, except four tests that assert the staged report, changed in S4b-4:
  - **ST2**, `test_the_document_in_the_contracts_order` (test_status.py:455): it asserts
    that `capacity.measured_at` is the request's time. From S4b-4 it is the report's own,
    the sampler's (§2.1), so the test asserts it equals the `measured_at` of the report it
    passed in;
  - **ST4**, `test_the_validator_checks_capacitys_branches_and_formats`
    (test_status.py:667): it pops `error` from the staged `unavailable` report to prove the
    schema requires it. A `none` report has no `error`, so the test builds its document with
    an `unavailable` report (`capacity.unavailable(...)` through `report`) for that
    mutation, and keeps the others;
  - **ST5**, `test_status_needs_a_key_and_redacts_for_infer` (test_http_status.py:137): it
    asserts `doc["capacity"]["source"] == "unavailable"`; with the harness's default `none`
    case it asserts `none`;
  - **unmarked**, `test_float_fields_are_the_eight_in_the_tds` (test_config.py:370):
    `capacity_probe_timeout_s` makes nine float fields; the test is renamed for nine and
    lists it (TD-slice-4b §2.6).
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

## Appendix C — #171 scenarios

The scenario pass for S4b (#171) listed 27 scenarios no §8 row of revision 2 stated. Each is
now a case of the test IDs below, or dropped with its reason. "#" is #171's row.

| # | Scenario | Test ID |
|---|---|---|
| 1 | the real service-tree lookup | CP7 (new) |
| 2 | the real `/api/ps` client | CP8 (new) |
| 3 | a `size_vram` missing, negative, a string or a float | M3 |
| 4 | a model loads during a measurement | M2 |
| 5 | WDDM: every tree row `[N/A]`, `size_vram > 0` | M3 |
| 6 | service not found, or process query failed, with `size_vram > 0` | M6, M5 |
| 7 | the cross-check fails on attempt 1 and passes on a retry | M6 |
| 8 | more than one device, `size_vram > 0`, no tree memory | M4 |
| 9 | `[N/A]` only on a row outside the tree | M3 |
| 10 | two devices, one numeric and one `[N/A]` | M4 |
| 11 | `free + ollama_used > total` | M1 |
| 12 | `Σ size_vram > total − free` | M3 |
| 13 | the 1 % check on `memory.used` and `memory.free` apart | M7 |
| 14 | two devices, one agreeing, one differing on every attempt | M7 |
| 15 | lists or totals differ on attempt 1, agree on a retry | M7 |
| 16 | a malformed process row (`pid`, `used_memory`) | M5, M17 |
| 17 | a malformed inventory row; a name with a comma; output past `OUTPUT_CAP` | M13, M17 |
| 18 | Apple, Metal unreadable, `hw.optional.arm64 = 0` | M10 |
| 19 | cgroup v1; a pinned NVIDIA probe on macOS | CP7, M6 |
| 20 | `run` while an abandoned child lives | CP4, M13 |
| 21 | a late waiter; a cancelled only waiter and a hung thread | M14 |
| 22 | P12 after another test's status request | P12 |
| 23 | a missing or malformed `SERIATIM_NODE_PROBE_FIXTURE` | CP3 |
| 24 | the `capacity` line for a transition; no PID, path or name in any line | M14 |
| 25 | `last()` before the first measurement and after the cache ages out | M14 |
| 26 | the capture tool and a GPU process that is not Ollama | CP5, M15 |
| 27 | no GPU model, node name or node count in the probes | dropped |

**Row 27, dropped.** REQ-44 lists the probes among the "platform adapters … which by nature
know their platform", and §8.1 has every case run on placeholder device names (`gpu-0`,
§2.7), so a probe whose behaviour hung on a GPU model's name, a node's name or a count of
devices would fail its fixtures (M1, M4, M15). What is left, a literal that no branch uses,
can't be recognised by a rule (a model name has no fixed form); review covers it, as M16's
limit says for computed sizes. The probes take no node name or count as an input: no S4b
setting carries one (§6).

So: 26 mapped, one dropped; three new IDs (M17, CP7, CP8), and new cases in M1 to M7, M10,
M13 to M15, CP3 to CP5 and P12.
