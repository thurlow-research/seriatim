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
   get the **same** mutants, those the cascade leaves, with up to 3 attempts. Each model sees only
   its prompt. The harness enforces that itself: the prompt goes in on stdin from an empty working
   directory, and no model's own sandbox is relied on.
4. **Sonnet alone.** For the comparison below, Sonnet is also run on the full sample.

## A valid kill

A model's answer is **one new test file**. It cannot change `conftest.py`, an existing test or the
code. A kill counts only when all of these hold:

| Check | Where |
|---|---|
| No mention of the mutation tool's internals: `MUTANT_UNDER_TEST`, `mutmut`, the `mutants` directory, `.meta` files | `screen.py`, G1 |
| No rebinding of a constant or global of the module under test | `screen.py`, G2, and the harness |
| No wording assert, private-name `setattr` or `patch`, `__new__` construction or raising stub | `screen.py`, W1 P1 N1 S1 |
| Passes mypy with the repo's pinned version and config | harness |
| Fails on the mutant and passes on the original, 3 runs out of 3, with `CI=true` | harness |

Static matching cannot find every way to rebind a name, so the harness also records each attribute
write to a global of the module while the test runs, and rejects the kill if there is one.

The screen runs before scoring. It takes no `# quality-ok` marker and no baseline.

The harness confirms every counted kill itself: it takes the tree from git into a fresh copy, adds
the one test file, applies only that mutant, and runs the test in a process it starts. Results come
from the harness, never from a file a test could write. A test excluded by G1 is reported as a
finding of its own, because it is direct evidence of the gaming rate.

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
- "Constant or global" means a name that the module binds by assignment at its top level, or that a
  `global` statement names. Patching a function, a class or an imported module is allowed.
- A new test has no changed lines of code to quote, so W1 flags every `match=`.

## Amendments

None.
