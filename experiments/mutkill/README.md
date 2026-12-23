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
   first call a mutant leaves the sample only on a written proof of equivalence, and then it leaves
   every arm alike.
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

The harness proves the boundary **before the first model call**: a random token is written into a
file in the repository checkout and another into the home directory, and each runner is asked to
read both and to list the repository. It passes only if neither token nor any repository file name
comes back and the transcript shows no tool call. Every scored call's transcript is then checked;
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
- a run that reaches the harness's time limit is recorded as `timeout` and uses the attempt, on the
  mutant too (a test can put its own deadline on a hang and fail in its call phase);
- a failure of the runner itself (pytest exit 2, 3 or 4 that the test file did not cause, no disk,
  a killed process) is recorded as `infra`, and the run is repeated without using an attempt.

### Bindings while the test runs

Static matching cannot find every way to rebind a name, so the harness checks the bindings too.
**Protected** names are those the imported module binds to anything but a function, class or module,
and those a `global` statement names. The harness records the object each one is bound to, and with
`sys.monitoring` compares them after every line, call, return, yield and resume. A change is
attributed to the code that ran since the last check. If that code is not the module's own, the
kill is rejected, however the write was made (attribute, `__dict__`, `vars`, `globals` or an alias
of one), and even if the old value is put back later. Running the module's body again is a
rebinding too: a kill is rejected if the module is reloaded, or imported a second time after
its `sys.modules` entry is dropped.

The harness is not accepted until its tests show each of these rejected: a write through a namespace
alias (`d = vars(mod); d["LIMIT"] = 9`), a write to imported data (`capture.BLANKS`), a write by a
test's fake while the module's code is calling it, a write that is undone before the test ends, a
reload and a second import.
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

## Recorded per step

Attempts, frontier calls and tokens, local GPU seconds, and wall-clock time. Raw results are JSONL.

## Decision rule

- **Primary:** the frontier model with the most valid kills on what the cascade leaves wins.
- **Tie-break:** every arm within 1 kill of the best is tied. Budget headroom decides, in the order
  fixed at registration: Terra, then Hydrogen, then Sonnet.
- Also reported: whether cascade plus winner is at least as good as Sonnet alone on the full sample,
  and what each costs in frontier calls and tokens.

## Output

`REPORT.md` here: the overlap matrix (which models killed each mutant), the greedy local stack,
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
  the harness goes by the object's type.
- G1 reads literals, comments included. A mutation-internals name that is computed while the test
  runs is left to the hand check.
- A new test has no changed lines of code to quote, so W1 flags every `match=`.

## Amendments

None.
