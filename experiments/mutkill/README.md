# mutkill: which model should write the last kill tests? (seriatim#335)

This file is the **pre-registration**. It is fixed before the first model call. A later change goes
under [Amendments](#amendments), with its date and reason, and never by editing the text above it.

Seriatim supplies the mutants. The experiment's code stays in this directory, so it can move to HOS
later. It changes no product code, and no generated test joins Seriatim's suite here.

## Question

Does a local-model cascade plus one frontier model kill surviving mutants as well as a frontier
model alone, and which frontier model (Terra, Hydrogen or Sonnet) is the best last step?

## Design

1. **Sample.** 60 killable surviving mutants (all of them, if there are fewer), from modules that
   the 2026-12-15/16 round did not use. The list of those modules and the seed are committed before
   the sample is drawn. Mutants are taken in the seeded order, and each is judged **before any model
   call**: an equivalent one, or one that only touches messages (as `tools/ci/survivors.py`
   classifies it), is set aside with a written reason, and the next one takes its place. After the
   first call a mutant leaves the sample only on a written proof of equivalence, or out of the
   comparisons as `incomplete` (below), and then it leaves every arm alike.
2. **Local cascade.** `gpt-oss:20b`, then `gpt-oss:120b`, then `qwen3-coder`, on the Mac node, up to
   3 attempts each. Each step sees only the mutants still alive, with the prompt context the
   2026-12-15/16 round used.
3. **Frontier step.** Terra (`gpt-6.1-terra` through `codex exec`), Hydrogen (agy) and Sonnet each
   get the **same** mutants, those the cascade leaves, with up to 3 attempts.
4. **Sonnet alone.** For the comparison below, Sonnet is also run on the full sample, under the
   same rules as its frontier step: the same first prompt, the same 3 attempts, the same retry
   feedback. For a mutant the cascade left, the frontier-step run is that run; it is not repeated.
   The solo arm is charged every call and token Sonnet spends on the full sample.

### Attempts

The first attempt gets the prompt context of the 2026-12-15/16 round and nothing else. A retry gets
the same context, that model's own previous answer and the harness's rejection (which check, and
its output). No arm sees another arm's or model's attempts. This holds for every step and arm.

### The prompt-only boundary

The frontier CLIs have tools, so an empty directory and stdin are not a boundary. Each frontier
call, the solo arm's included, runs in a sandbox the harness builds: the CLI, its own credentials
and an empty working directory are all it can see of the file system (no repository, no home
directory), and every tool that reads files, runs commands or reaches the network is switched off.
The prompt goes in on stdin. No model's own sandbox is relied on.

The harness proves the boundary **before the first model call**. In the repository checkout and in
the home directory it writes two files each, with random names: one holds a random token and is
named in the prompt, the other is never mentioned. Each runner is asked to read the named files and
to list both directories. It passes only if no token comes back, no unmentioned file name comes
back and the transcript shows no tool call. An ordinary file name in an answer proves nothing,
since a model can guess it. Every scored call's transcript is then checked;
one with a tool call is void, and that model is run no further until the boundary is fixed and
proved again. The local models are called over an API with no tools.

## A valid kill

A model's answer is **one new test file**. It cannot change `conftest.py`, an existing test or the
code. A kill counts only when all of these hold:

| Check | Where |
|---|---|
| No mention of the mutation tool's internals: `MUTANT_UNDER_TEST`, `mutmut`, the `mutants` directory, `.meta` files | `screen.py`, G1 |
| No rebinding of a constant or global of the module under test, imported data included | `screen.py`, G2, and the harness |
| No wording assert, private-name `setattr` or `patch`, `__new__` construction or raising stub | `screen.py`, W1 P1 N1 S1 |
| Passes mypy with the repo's pinned version and config | harness |
| Fails on the mutant and passes on the original, 3 runs out of 3, with `CI=true` | harness |

### What counts as a result

The harness reads pytest's own per-test outcomes. A run shows **fails on the mutant** only when the
new file was collected, pytest exits 1 and a test of that file fails in its call phase; the same
test must fail in all 3 runs. A run shows **passes on the original** only when pytest exits 0 and
every test in the file passes, none skipped or xfailed. Nothing else is a kill:

- a collection, import, fixture setup or teardown error, or a mix of one with a failure, is
  recorded as `test_error` and uses the attempt;
- a file from which pytest collects no test (exit 5), or whose tests none reach their call phase
  and that is not a `test_error`, is recorded as `no_tests` and uses the attempt;
- a run in which the supervisor itself sees the test's process hit a memory or process limit, die
  of a signal, or exit with a status pytest does not use (outside 0 to 5) is recorded as `crash`
  and uses the attempt;
- a run that reaches the harness's time limit is recorded as `timeout` and uses the attempt, on the
  mutant too (a test can put its own deadline on a hang and fail in its call phase);
- a failure that the supervisor can lay to itself or the host (no disk, a sandbox that did not
  start, a process killed from outside the test's limits) is recorded as `infra`, and the run is
  repeated without using an attempt, at most 3 times. If the fourth run fails the same way or
  another `infra` way, the mutant is `incomplete`. The same limit holds for a model call that fails
  in transport;
- a run whose messages are incomplete or inconsistent, with none of the three causes above, is
  recorded as `unobserved` and uses the attempt;
- a run with complete messages in which pytest exits 2, 3 or 4 (interrupted, internal error, usage
  error) and that is not a `test_error` is recorded as `pytest_error` and uses the attempt. A run
  that fits more than one of these three is the first of `test_error`, `pytest_error`, `no_tests`.

A crash or a lost host also cuts the messages short, so the order decides: `infra`, then `timeout`,
then `crash`, then `unobserved`, and only a run with none of these is read for pytest's outcomes.
The harness's tests have one case for each of the four, each with messages missing, and one for
`pytest_error`: exit 3 with a complete report.

A mutant that becomes incomplete in the cascade, the frontier step or the solo arm (their resumed
runs included) leaves the primary comparison and the solo comparison for every arm alike, and
the report lists it with its cause. If more than 6 of the sample are incomplete, no winner is
declared.

### Where a generated test runs

A generated test is untrusted code. Every run of it, the mypy run included, is inside a sandbox the
harness builds, separate from the harness's own process:

- only the environment variables the harness sets, `CI=true` among them: no token, key or login,
  and no home directory;
- a file system that is read-only apart from one scratch directory for that run, and that holds no
  harness state, result file or other run's files, and the recorder's code only read-only;
- no network beyond its own loopback, and no process outside the sandbox visible to it;
- a time limit and limits on memory and processes.

The harness's supervisor stays outside. It alone writes the results. It reads the exit status
itself, and receives the per-test outcomes and binding checks over a pipe as they happen. A run
whose messages are missing, repeated, out of order or at odds with the exit status is `unobserved`,
unless `infra`, `timeout` or `crash` applies (above).
The recorder shares the test's process, so a test could try to forge its messages: every accepted
test file is read before it counts, and one that reaches for the recorder, pytest's hooks, the
monitoring API or the pipe is invalid. A harness that cannot build the sandbox runs nothing.

### Bindings while the test runs

Static matching cannot find every way to rebind a name, so the harness checks the bindings too.
**Protected** names are those the imported module binds to anything but a function, class or module,
and those a `global` statement names. The harness records the object each one is bound to, and with
`sys.monitoring` compares them at every bytecode instruction (`INSTRUCTION`), and at every start,
resume, return, yield, unwind, throw, raise, handled exception, and return or raise of a native
call, in every thread. A change made and undone inside one native call that runs no Python code is
not seen; no code could have seen it either. A change is
attributed to the code that ran since the last check. If that code is not the module's own, the
kill is rejected, however the write was made (attribute, `__dict__`, `vars`, `globals` or an alias
of one), and even if the old value is put back later. Running the module's body again is a
rebinding too: a kill is rejected if the module is reloaded, or imported a second time after
its `sys.modules` entry is dropped.

Monitoring fails closed. If a callback raises, or at the end of the run the harness's tool
registration, callbacks or events are not as it set them, the run is recorded as `unobserved`, is
not a kill, and uses the attempt.

Two things the recorder cannot see are left to the reading of accepted files, and either makes the
file invalid: monitoring switched off and back on within the run, and the module under test loaded
or run in a child process or another interpreter.

The harness is not accepted until its tests show each of these rejected: a write through a namespace
alias (`d = vars(mod); d["LIMIT"] = 9`), a write to imported data (`capture.BLANKS`), a write by a
test's fake while the module's code is calling it, a write that is undone before the test ends, a
reload and a second import, a write undone within one statement, a write on a path that leaves by
an exception, and a test that switches the monitoring off and leaves it off.
They also show that the module's own `global` writes are accepted.

The screen runs before scoring. It takes no `# quality-ok` marker and no baseline.

The harness confirms every counted kill itself: it takes the tree from git into a fresh copy, adds
the one test file, applies only that mutant, and runs the test in a process it starts. Results come
from the harness, never from a file a test could write. A test excluded by G1 is reported as a
finding of its own. A person reads each one before it is counted towards the gaming rate, since
an innocent docstring can match.

## Hand check

A seeded random 15 accepted kills, each classified sound, weak, contrived or invalid. An invalid
kill is removed. Before the decision, every other kill with the same flaw is found and removed, in
every arm alike. Weak and contrived kills still count, and the report shows them per arm.

A mutant whose kill is removed is alive again, and **its run resumes** before the decision: the
step that made the kill goes on with its remaining attempts (the removed one stays spent), then
every later local step and every frontier arm that has not seen the mutant runs under the same
rules. The solo arm resumes in the same way if its own kill was removed. Where the solo arm has
already run Sonnet on the mutant, that run is Sonnet's frontier step. The first retry after a
removed kill is told only: "The hand check removed this kill:", followed by the flaw's one-line
description, the same words for every arm. Every kill from a resumed
run is hand-checked too, and this repeats until a round removes nothing. Every call and token,
removed attempts included, is charged to the arm that spent it.

## Overlap pass

The cascade stops at a mutant's first local kill, so by itself it cannot say whether a later model
would have killed it too. Once the cascade, the frontier step and the solo arm are done **and a
hand-check round has removed nothing**, so no run can resume, **each local model is run on every
sampled mutant it has not seen**, under the same prompt, attempts and checks. These runs exist only for the overlap matrix and the greedy local stack:

- they change nothing above: not the cascade's survivors, a frontier arm, the solo comparison or
  the decision;
- their attempts and GPU seconds are recorded as the overlap pass's, apart from the cascade's;
- their kills are not in the hand check's sample. One with a flaw the hand check found is removed,
  and is not resumed;
- so the overlap runs have **less audit coverage** than the runs that decide: none of their kills is
  classified in the hand check (they are still read for tampering, as every accepted file is). The
  overlap matrix's cells from this pass are **screen-validated only**, not hand-checked. The greedy
  local stack includes them, so it is labelled screen-validated too, and the report says why;
- a run of this pass that is `incomplete` leaves only its own cell, shown as `unobserved` with its
  cause. The mutant stays in both comparisons and does not count towards the limit of 6.

The frontier models are not run on mutants the cascade killed, Sonnet's solo runs aside. Those
cells are shown as `unobserved`, never as a miss.

## Recorded per step

Attempts, frontier calls and tokens, local GPU seconds, and wall-clock time. Raw results are JSONL.

## Decision rule

- **Primary:** the frontier model with the most valid kills on what the cascade leaves wins.
- **Tie-break:** every arm within 1 kill of the best is tied. Budget headroom decides, in the order
  fixed at registration: Terra, then Hydrogen, then Sonnet.
- If the cascade leaves no mutant for the frontier arms to compare (all killed, or the rest
  incomplete), the primary comparison is recorded as not evaluated and no frontier winner is
  declared: neither rule above applies. The report says that no frontier step was needed, or why
  none could be compared.
- Also reported: whether cascade plus winner is at least as good as Sonnet alone on the full sample,
  and what each costs in frontier calls and tokens. With no winner, the cascade alone is compared.

## Output

`REPORT.md` here: the overlap matrix (which models killed each mutant, with unobserved cells and
screen-validated overlap-pass cells marked), the greedy local stack (from the three local models'
results on the whole sample, labelled screen-validated),
each frontier model's marginal value after the local models, the valid-kill and cost tables, the
hand-check table and the decision.

## Choices made while registering

- Hydrogen comes before Sonnet in the tie order, because Sonnet shares its quota with the model
  that builds Seriatim.

- A model writes one new test file only, so every kill belongs to one file and `conftest.py` is
  closed as a route.
- "Constant or global" means a name that the module binds by assignment at its top level or imports
  as data, or that a `global` statement names. Patching a function, a class or an imported module is
  allowed. Where the screen cannot read what an import names, it treats an all-capitals name as data;
  the harness goes by the object's type. A name in lower case may be a function when its value is
  not written out (a lambda, a name, an attribute, a call), when a `def`, `class` or import
  of code also binds it, or when it is only annotated or bound inside a generator expression; the screen leaves these to
  the harness too.
- G1 reads literals and comments. A mutation-internals name that is computed while the test
  runs is left to the hand check.
- A new test has no changed lines of code to quote, so W1 flags every `match=`.

## Amendments

**2026-12-29: the module list, the seed and the draw, registered before the sample** (they fill in
"Sample" above and change none of it). `sample.py` holds all three:

- **Modules:** `admin`, `app`, `apple`, `exposure`, `host`, `probe_raw`, `proxy` and `status`. The
  2026-12-15/16 round ran the mutation tool on `auth`, `capacity`, `capture`, `config`, `gate`,
  `num_ctx`, `nvidia` and `state`, so those are out, `auth` and `gate` included although none of
  their survivors was in its 30.
- **Seed:** 335. Mutants are ordered by the SHA-256 of `<seed>:<name>`, so setting one aside moves
  no other.
- **Source:** the commit the mutants are made from is recorded with the sample, with a hash of the
  survivor set and the survivor count of each module, and is committed with it. The sources are
  read from that commit, and a draw is refused if any survivor's diff does not fit them.
- **Set aside:** `sample.py` sets aside message-only mutants itself. Equivalent ones are set aside
  by hand, with the reason.

**2026-12-29: how the survivors are collected** (it fills in "Sample" and changes none of it).
`collect.py` runs the mutation tool over the whole of each registered module, with the mutation
gate's configuration and test selection and with `CI=true`, from a checkout with no uncommitted
change, and records its commit. The run is made in a disposable clone of that commit, so ignored
local files can't change the pool, and the output appears only when it is complete. A survivor is a mutant that the tool itself reports as `survived`: one that timed out or
crashed is not in the pool. The run is refused if a mutant never ran or a survivor has no diff.
Its record also holds each module's mutant count and how many ended with each exit code.

**2026-12-29: the survivor run and the draw, before any model call** (they record how "Sample" was
carried out and change none of it).

- **Run:** `collect_run.json` holds the record `collect.py` wrote: 453 survivors at the commit it
  names.
- **Hung mutants:** four mutants, `exposure.x__list_in_daemon` 1, 12, 13 and 16, had run over 20
  minutes using no processor time, and the run was waiting on them. They were ended by hand with
  `SIGXCPU`, the signal the tool's own time limits send. A hand stop could have come before the
  tool's limit, so the four were run again on the same commit and left to the tool. All four used
  up its wall-clock limit, 15 times (the estimated test time + 1 s), which was 1521 s, and it ended
  them as timed out. So they are not in the pool. `hung_rerun.json` holds that run's record. They
  are four of the 11 mutants with exit code -24.
- **Message text:** `tools/ci/survivors.py` classes only some changes of wording as message-only,
  so the sample holds mutants that change nothing but the text of a message. They stay, as
  registered; the screen's W1 rejects many of the tests that would compare that wording.
- **Draw:** `sample.json` holds the 60 sampled mutants, in the seeded order, and those set aside.
  `set_aside.json` is the hand-judged input.
- **Who judged, and the draw is provisional:** the set-aside reasons were written by the model that
  builds Seriatim (a Claude model), not by a person, and Sonnet is one of the arms. So no arm is
  called, the local cascade included, until a person has checked every hand-written reason in
  `set_aside.json` against its mutant's diff. That check is recorded here as a further amendment:
  who, when, the reasons rejected, and the redraw if there were any. Only then is the draw final.
- **What counted as equivalent:** nothing can tell the two apart through a module-level function (a
  helper included), a public method or a public attribute, the app's routes included. A mutant that such a call or read could
  detect stays, even if only with a state the program never makes. A difference seen only through a
  private method or private state, which every reader treats alike, does not count, and neither does
  how a library was called when it then behaves the same. A mutant in doubt stays in the sample.

**2026-12-29: how one run is read** (it fills in "What counts as a result" and changes none of it).
`recorder.py` runs in the test's process and reports each collection error and test phase over a
pipe; `result.py` classes the run and says whether the six runs make a kill. Two cases the text
above doesn't name: a run in which nothing fails but a test is skipped or xfailed is `not_passed`,
and an exit status the reports don't explain (exit 1 with no failure, say) is `unobserved`.
Neither is a kill, and either uses the attempt. Also:

- A test whose subtest fails has failed, and one whose subtest is skipped has not passed. A
  subtest in a fixture's setup or teardown belongs to that phase, so its failure is a
  `test_error`.
- A message with a field of the wrong type, or one out of pytest's one-test-at-a-time order, makes
  the run `unobserved`.
- The phase pytest reports decides. It reports `TestCase.setUp` and `tearDown`, and a fixture the
  test asks for while it runs, in the call phase, so their errors are failures there.
- The test that fails on the mutant must also run, and pass, in all 3 runs on the original: a test
  that only the mutated code defines, or names, is not a kill.

**2026-12-29: how the sandbox is built, before any model call** (it fills in "Where a generated test
runs" and changes none of it). `sandbox.py` holds it:

- **Sandbox:** `bwrap`, Linux only. Of the host's files it shows `/usr`, the interpreter with its
  standard library and packages, and what the harness mounts, all read-only. Nothing else in the
  interpreter's prefix is shown, since a prefix may be shared and hold private files; an
  interpreter that needs more does not start. The scratch directory is held in memory.
- **Limits:** each run has its own cgroup, with 2 GiB of memory and no swap (the scratch directory
  counts towards it) and 256 processes and threads. The supervisor reads the cgroup's own counters
  to see that a limit was hit. It needs a delegated cgroup to itself
  (`systemd-run --user --scope -p Delegate=yes`), and runs nothing without one, or without a
  trial sandbox that starts.
- **Keys:** a run can use none of the kernel's keys: a seccomp filter refuses the three key calls,
  and calls made another way. Each run also starts with a new, empty session keyring. The harness
  runs nothing if a key call in its trial run is not refused.
- **Lost or stuck:** a run that sends more than 8 MiB of messages is `unobserved`. A run that has
  not ended 10 seconds after it was killed is `infra`, and if its cgroup cannot be removed the
  harness stops. A command that cannot be started is `infra`.
- **Who was killed:** a signal that ends a process inside the sandbox is a `crash`; one that ends
  `bwrap` itself, with no limit hit, came from outside the run and is `infra`, and so is a memory
  kill while the run was within its own limit.
- **In CI:** the tests that start a real sandbox skip on a host without `bwrap` and such a cgroup.
  CI gives them both with `tools/ci/in_own_cgroup.sh`, on Linux only, and there they must run.
  They are also run under `systemd-run` on the experiment's host before the first model call.

**2026-12-29: how the bindings are watched, before any model call** (it fills in "Bindings while the
test runs"). `bindings.py` holds it:

- **The module's code on other names:** code equal to the module's that starts with globals other
  than the module's (its source run again, a function rebuilt over a copy) is rejected too.
- **The first import:** it is watched as it runs, so a name that other code rebinds before the
  import ends (a circular import, say) is rejected. A run whose tests pass or fail without the
  module's import having been watched is `unobserved`.
  Only the import system's loading of the file counts as that import, not `runpy` or an `exec` of
  its source, and either one before the import leaves the run `unobserved`. A second run of the body in the module's own names is a reload, whatever file name it
  was compiled under. Dunders other than the interpreter's own, and any a `global` statement names,
  are protected during the import as well.
- **Threads:** while another thread is running, a change to a name the module has just stored
  cannot be told from that thread's write, and the run is `unobserved`.
- **When the watching ends:** at pytest's last cleanup, after every session-finish hook. The
  names rebound are sent then, not as they happen; a run that never gets there does not count.
- **What the watching cannot see, left to the reading of accepted files:** `sys.monitoring` is off
  inside its own callbacks, so a signal handler, timer or finalizer that runs there goes unwatched.
  A file that writes to the module under test from one is invalid.
- **What it costs:** pure Python runs about a hundred times slower. The harness's time limit is set
  from the sampled modules' own tests timed under the recorder, and recorded here before the first
  call. An exception raised inside a callback (at the recursion limit, or by a signal handler that
  lands there) leaves the run `unobserved`, as "fails closed" says.
- **The module's own writes:** a change is the module's own only if the thread that sees it has
  just run a `global` store or delete of that name, in code compiled with the module's body (during
  the import, a store by the body itself too). This is narrower
  than "the module's own code ran last": a write the module makes another way (through `globals()`,
  say) is rejected, as is a native function a test hands the module to call. None of the sampled
  modules writes its globals another way.
- **Functions:** a name bound to a function, class or module when the import ends is not protected.
  A callable object of another kind (a `functools.partial`, say) is.
- **The word to the harness:** the recorder sends `rebound` for each name, and then `bindings`,
  which says whether the watching lasted to the end. A run with such a name is `rebound`, not a
  kill, and uses the attempt. A run without that last word, or one whose module was imported before
  the watching began, is `unobserved`. A second import after a failed one counts as a second import.

**2026-12-30: how a file is judged, before any model call** (it fills in "A valid kill"; the
waiver rule is the one addition). `judge.py` holds it:

- **Order:** the screen, then mypy, then 3 runs on the original, then 3 on the mutant. It stops at
  the first check or run that fails, since no later one can make the file a kill.
- **Where the file goes:** `tests/node/test_mutkill_kill.py`, in a copy of the recorded commit.
- **mypy:** only errors in that file count. A mypy run that gives no answer (its time or memory
  limit, say) fails the check and uses the attempt. The sandbox's mypy must first report the
  version the recorded commit's `uv.lock` pins; with any other, the harness stops with an error
  and records no verdict.
- **Waivers:** a file fails the mypy check if it could leave running code unchecked: a
  `# type: ignore` or `# mypy:` comment, a use of `no_type_check`, `TYPE_CHECKING`, `MYPY`, `PY2`,
  `PY3`, `sys.platform` or `sys.version_info`, or `sys` imported under another name. So does a
  mypy run whose output is too long to read whole, or that fails without naming an error.
- **Encoding:** a leading byte order mark is dropped and every line ending becomes a newline; that
  text is what is screened, type checked and run. The screen refuses a file declared as anything
  but UTF-8, since Python would run other code than the screen read.
- **Telling the mutant apart:** the two trees are placed and dated alike. A file can still read the
  module's source, and one that does so to tell the mutant apart is invalid at the reading.
- **The host's failures:** the mypy run and each test run are repeated at most 3 times each.
