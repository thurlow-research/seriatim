# How Seriatim follows the engsys CI/CD guidance

Status: **proposed**, for review beside engsys's guidance (`docs/ci-cd.md`, engsys PR #39, at
commit `d11dba1` and the reviews of both). A description of what runs today, `docs/CI-CD.md`, is
still pending in [pull request #510](https://github.com/thurlow-research/seriatim/pull/510) and is
not on `main`. Unless marked *built* or *in
place*, nothing here exists yet. Section 9 lists where the guidance doesn't fit Seriatim.

Seriatim is a public repository in an organization. So a pull request's code never runs on a
persistent runner, and fallback applies. No pool size is assumed in the workflows. Organization,
account and runner group names belong in the private deployment inventory.

## 1. Every job

**Runners:** *code* is the guard's `code-runner` (VM pool; GitHub-hosted in a fallback).
*Data* is `data-runner` (host pool; GitHub-hosted in a fallback). *Hosted* is always
GitHub-hosted. *PR* is `pull_request`; *PRT* is `pull_request_target`.

| Job | Lane | Workflow | Events | Runner |
| --- | --- | --- | --- | --- |
| `Route (data)`, `Route (main checks)`, `Route (code)`, `Route (record)` | control | each workflow with lane jobs | that workflow's | hosted |
| `lint`, `contract-lint`, `ip-literals`, `gitleaks`, `ignore-lint`, `bandit`, `pip-audit`, `trivy` | data-only | `data-checks.yml` | PRT | data |
| `pr-size`, `test-quality` | data-only | `data-checks.yml` | PRT | data |
| the same checks but the last two | ordinary, on reviewed code | `main-checks.yml` | push to `main`, weekly, dispatch | data |
| `pip-audit` (Windows, macOS) | as the workflow | both of the above | both | hosted |
| `suppressions` (lists new ones for the overseer) | data-only | `data-checks.yml` | PRT | data |
| `Data-only gate` | control | `data-checks.yml` | PRT | hosted |
| `private-terms-source` (refuses a fork on PRT until both approvals, section 3; passes on push) | control | `private-terms.yml` | PRT, push | hosted |
| `private-terms-scan` | holds a secret (section 7) | `private-terms.yml` | PRT, push | hosted |
| `private-terms` (the required check over the two) | control | `private-terms.yml` | PRT, push | hosted |
| `Main checks gate` | control | `main-checks.yml` | push to `main`, weekly, dispatch | hosted |
| `gitleaks (branches)`, not required | code | `secret-scan.yml` | push to any branch but `main`, and tags | hosted |
| `promotion-source` | control | `promotion-source.yml` | PRT into `ppe`, `prod` | hosted |
| `Threshold changes` (section 3) | control | `data-checks.yml` | PRT into `main` | hosted |
| `package-build`, `typecheck` | code | `ci.yml` | PR, push | code |
| `test-linux`: tests, then the *coverage step* | code | `ci.yml` | PR, push, weekly | code |
| `mutation-plan` (after `test-linux`; its own steps run no pull request code, see below) | code, planner from `main` | `ci.yml` | PR, push, weekly | hosted |
| `test` (Windows, macOS) | code | `ci.yml` | PR, push | hosted |
| `ppe` | code | `ci.yml` | PR, push | hosted until a VM canary passes (section 7) |
| `test-quality-types` | code | `ci.yml` | PR | code |
| `mutation-shard` (several shards each) | code | `ci.yml` | PR, push, weekly | code |
| `mutation` (merge), `mutation-report`, `td-test-ids` | report reader, scripts from `main` (see below) | `ci.yml` | PR, push (`mutation` also weekly) | hosted |
| `ci` | control, the code lane's gate | `ci.yml` | PR, push, weekly | hosted |
| `checksums`, `record` (Linux) | code | `record-capacity.yml` | PR (paths), dispatch | code |
| `record` (Windows, macOS) | code | `record-capacity.yml` | PR (paths), dispatch | hosted |
| `plan`, `mirror` (`ppe-mirror`) | release | `ppe-mirror.yml` | push to `main`, restricted dispatch | hosted |
| `build`, `publish` | release | `release.yml` | protected `v*` tags | hosted |
| `deploy` | release | `deploy.yml` | push to `ppe`, `prod` | dedicated (section 7) |

The `security` workflow goes away into `data-checks.yml` and `main-checks.yml`. So does
`secret-scan`, but for branch pushes: it scans full history on every push today, so
`secret-scan.yml` keeps that scan for every other branch and tag (`push` with
`branches-ignore: [main]` and `tags: ['**']`), with a branch pushed without a pull request
included. It scans with the branch's own settings, as today, and gates nothing. Both new
`gitleaks` jobs scan full history too. **Decided:** it moves to a GitHub-hosted runner. A lone
branch or tag push may never be followed by another, so a run queued for a pool that is down
could wait until GitHub fails it at its queue limit, and that push would never be scanned; a hosted one needs no route, fallback or restart; reply to overrule. The
change that moves it updates SPEC §7.9's runner group row and ADR-001 T17, and shows that a branch
push is scanned with the VM pool unavailable.
Jobs that run code stay on single-use runners on **every** event, `main` included (section 7).
*From `main`* names the script a job checks out, not its workflow. On `pull_request` the workflow
file is the pull request's own, so one that changes `ci.yml` (a restricted path) can change what
`mutation-plan` and the report readers run.

Job names are unique across workflows: a `data-checks.yml` check job ends in `(data)`, a
`main-checks.yml` job in `(main)`, and each `pip-audit` job names its platform, so the new jobs
can't be taken for the old ones while both run (section 3). `record-capacity.yml` is a tool run, filtered by path: it is
in no gate and isn't required.

*Today (#492), unlike the table:* `promotion-source`, `plan` and `mirror` run on the VM pool while
`ENGSYS_VM_LABEL` is set (SPEC §7.9). The table gives the target. The change that moves them to
GitHub-hosted updates SPEC §7.9's runner group row and ADR-001 T17.

*Built (#527):* every job that the VM pool takes runs on GitHub-hosted runners instead for a pull
request from another repository, or with a missing head repository (SPEC §7.9). This is a routing
rule in each `runs-on`, not the guard described here, and a fork's edited workflow can bypass it.

*Built in #510, not yet merged:* coverage is a named step of `test-linux`; `test` is Windows and macOS only; mutation
starts only after `test-linux` passes.

## 2. The data-only lane

Every job in `data-checks.yml` meets the rules the same way:

| Rule | How |
| --- | --- |
| 1. workflow from `main` | PRT, with a concurrency group per pull request that cancels superseded runs |
| 2. tools from `main` | `trusted/` checked out at the workflow's commit; packages only from `main`'s hash-pinned tools lock (section 3), no project installed; binaries checksum-pinned |
| 3. settings from `main` | passed explicitly, discovery off (table below) |
| 4. inert files | no checkout action: fetch the commit (below) into a fresh repository with `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`; refuse modes 120000 and 160000 from `git ls-tree -r`; write regular files only, without filters, text conversion or LFS; check again for links |
| 5. no authority | `permissions: {}` for the workflow, `contents: read` per job; no secret, no environment |
| 6. runner state out of reach | fresh home and temp directory, no cache; tool output captured privately, and only approved fields published, bounded. Keeping job processes from the runner's registration depends on engsys's host sandbox, proven before the host runner starts (section 6) |
| 7. required | `Data-only gate` |
| 8. event policy | section 6 |

| Job | Settings, and how the pull request's are ignored |
| --- | --- |
| `lint` | `--config` from `main`; `--no-cache`; `--no-respect-gitignore`; inline suppressions honoured; new ones go to the overseer (below) |
| `contract-lint` | `main`'s script and validator; a reference outside the file is refused **before** validation |
| `ip-literals`, `pr-size`, `test-quality` | `main`'s scripts and baselines, over Git objects |
| `gitleaks` | `--config` and ignore file from `main`; new allow comments go to the overseer (below) |
| `ignore-lint` | `main`'s script; reads the pull request's exception file as data, to validate it |
| `bandit` | settings and exceptions from `main`; new `nosec` comments go to the overseer (below) |
| `pip-audit` | a lock parser on `main` that refuses path, Git, URL and editable sources and index options; the audit is an advisory lookup over the validated name and version pairs, never resolver mode |
| `trivy` | `--config`, `--ignorefile` and `--secret-config` from `main` |

**New suppressions.** A data-only job lists every suppression a pull request adds (`noqa`,
`nosec`, type-check ignores, coverage and mutation pragmas, secret-scan allow comments). The
list is for the overseer, which judges each and escalates the risky ones. It doesn't fail the
pull request. Existing ones stay. The list is structured data (file, line, kind, rule code),
never the comment's text, so a comment can't address the overseer.

Before a job moves, a hostile-input test proves each of these: for example that no settings or
ignore file in the pull request is read, and no reference or link leaves it.

The code lane also checks that `uv.lock` matches the project, for each supported platform.

Because settings come from `main`, a pull request that changes one is judged by the old value
until it merges.

**Which commit.** Each check reads what it reads today. `pr-size`, `test-quality` and
`suppressions` compare the pull request's head with its base. The others read GitHub's **test
merge** (`refs/pull/N/merge`) as inert files, so a break that only the merged tree has still fails:
two pull requests can each pass alone and break `main` together. `pull_request_target` doesn't
supply that commit, so the job fetches it, waiting a bounded time, and fails unless its second
parent is the event's head and its first is on the event's base branch, at or after its base commit.
`data-checks.yml` also runs on `edited`, so a pull request retargeted to `main` is checked again. A conflicted
pull request has no current test merge and fails. That the ref is ready in time is untested. As
today, nothing re-runs a pass when `main` moves; `Main checks gate` checks the merged tree on the
push, and promotion requires it.

## 3. Gates and review

Each gate lists the jobs it waits for in its own `needs`, and never itself.

| Gate | Event | Expects |
| --- | --- | --- |
| `Data-only gate` | PRT | `Route (data)`, the `(data)` form of `lint`, `contract-lint`, `ip-literals`, `gitleaks`, `ignore-lint`, `bandit`, `pip-audit` (Linux, Windows, macOS), `trivy`, `pr-size`, `test-quality`, `suppressions` |
| `Main checks gate` | push to `main`, weekly, dispatch | `Route (main checks)`, and the `(main)` form of `lint`, `contract-lint`, `ip-literals`, `gitleaks`, `ignore-lint`, `bandit`, `pip-audit` (Linux, Windows, macOS), `trivy` |
| `ci` | PR | `Route (code)`, `package-build`, `typecheck`, `test-linux`, `test` (Windows, macOS), `ppe`, `test-quality-types`, `mutation-plan`, `mutation`, `td-test-ids`; every planned `mutation-shard` entry |
| `ci` | push to `main` | the same without `test-quality-types` |
| `ci` | weekly (full-scope mutation) | `Route (code)`, `test-linux`, `mutation-plan`, every planned `mutation-shard` entry, `mutation` |

A gate runs with `if: always()` and requires `success` from every expected job and matrix entry:
failed, cancelled, skipped or missing fails it. The one skip allowed is `mutation-shard` after a
verified empty plan. `mutation-report` never gates. `private-terms`, `promotion-source` and
`Threshold changes` are required checks of their own. The promotion App verifies `Main checks gate`
for the commit `ppe` or `prod` takes.

**The threshold check.** Judging with `main`'s thresholds keeps them in force during a pull
request, but doesn't show that a proposed lower one would take effect after merge.
`Threshold changes` does. It runs `main`'s code, reads the pull request's gate settings as Git
objects, compares them with `main`'s, and fails if the pull request loosens one (a minimum
lowered or a maximum raised, counting only values it changed from the merge base) or removes it, a baseline of allowed findings grows, or the
settings can't be read. The thresholds are combined and branch coverage and the mutation score
(minimums), and the `pr-size` limits (maximums); the baselines are `test-quality`'s. Today some are
written into `pr_size.py`; the coverage and mutation minimums are in the gate settings file,
`ci/gates.toml`, and the rest move into it. A failure clears only when
the maintainer's latest decision (defined below) approves the current head. An approval doesn't re-run a
`pull_request_target` workflow, so the maintainer then re-runs the job. It reads the pull
request's current head and reviews (`pull-requests: read`), and fails if that head isn't the
event's. A check run belongs to a commit, so a pass could show on a second pull request on the
same commit. The settings file and the baselines (under `tools/ci/**`) are among the team rule's
paths, so it still requires the maintainer on each pull request that changes them.

**Interim (#544).** The job is in `data-checks.yml`, is not yet required, and compares the two
minimums only; the maximums, the baselines and the check that the event's head is still the
current one are not built. The scoring jobs read `ci/gates.toml`
from the commit under test (`GITHUB_SHA`), which on a pull request is the test merge, so a change
to a minimum applies to that pull request's own run. Scoring a pull request with `main`'s values
is the planned follow-on. Until then the team rule is what keeps a lowered minimum out.

Before it is required, one test pull request lowers the coverage minimum by one point and another
raises a `pr-size` limit. Each must be red with no review and with the overseer's approval only,
green after the maintainer approves and re-runs it, and red again after a new push.

**The checks cutover keeps an overlap,** so no moved check is ever unrequired:

1. `data-checks.yml` and `main-checks.yml` are added. `ci`, `security` and `secret-scan` keep
   every job and prerequisite they have.
2. The owner makes `Data-only gate` required. A throwaway pull request for each moved check
   (`lint`, `contract-lint`, `ip-literals`, `pr-size`, `test-quality`, `gitleaks`,
   `ignore-lint`, `bandit`, `pip-audit` on each platform, `trivy`) fails it and must fail
   `Data-only gate`. A test also compares the gate's `needs` with the table above, which covers
   `suppressions`. A two-pull-request case proves the test merge is read: with an unused schema
   in the API contract on `main`, one pull request removes it and another adds a reference to it
   elsewhere in the file. Each passes alone. After the first merges, a push to the second (changing
   something else) must fail `Data-only gate`. The merged removal is the only change that lands.
3. The owner removes the `gitleaks` and `security` required contexts.
4. Only then does one pull request remove the old jobs from `ci` and the old workflows (but for
   the branch scan), updating SPEC §7.9 and §8.4, and the matching ADR-001 and TD references.

`Threshold changes` is added to the required checks after its own test (above). The approval
changes have their own order (section 10).

`ppe` stays a required check of its own until a cutover the maintainer approves. SPEC §8.3 and §7.9
both require it by name, besides its place in `ci`. The cutover's pull request updates both
sections, and before the context is removed a throwaway pull request shows that a failed `ppe` job
fails the required `ci`.
The new lane is tried with a real pull request from a fork before it is required; a dispatch
run doesn't prove it.

A gate's name can be imitated by another workflow, so gates stop mistakes; review stops attacks.

**Review.** The overseer reviews every pull request into `main`, and approves it, sends it back
or holds it. The maintainer is added on
top, only for restricted paths and escalations. A release into `ppe` or `prod` always needs the
maintainer. Changes that weaken or remove a gate, change deployment or promotion, change
repository settings or rulesets, or cut a release are escalations
([ruling A](https://github.com/thurlow-research/seriatim/issues/227#issuecomment-7646319943)).
The bypass is for emergencies only. No rule sends the maintainer anything else: human attention
is the scarcest resource.

| Control | What it does | State |
| --- | --- | --- |
| Team rule on `main` (*required reviewers*) | the maintainer's approval for `.github/**`, `tools/ci/**`, `ci/gates.toml` and, before the host runner starts, the other host inputs (below). In a public repository these run in trusted jobs, so a malicious change there is the main risk | *in place* (2026-12-29) |
| Overseer's hold | an escalation: a *request changes* review starting `Escalation hold:`, plus a review request to the maintainer. Released when the maintainer approves the head | *in place*, not yet exercised |
| Fork hold | the overseer holds **every** pull request from a fork once its review is clean, because a path rule can't catch a malicious change elsewhere, such as in `uv.lock` | to build (fork intake, below): the overseer reviews only the worker's pull requests today |
| Restricted dismissals | only the maintainer and the overseer's App can dismiss a review | *in place* (2026-12-29), with the human proxy's App also on the list |
| `overseer-approval`, a status from the overseer's App | shows whether the overseer's review is complete on the head; **not required** (below) | to build |
| `CODEOWNERS` `*` | the maintainer on every `ppe` and `prod` pull request | *in place* |

Every file that decides what the host runner installs or runs, or how its checks judge, joins the
team rule's patterns **before that runner starts**: the data lane's tools lockfile and gate
settings, each in its own file apart from `uv.lock` and `pyproject.toml`, its scripts and
baselines, `.gitleaks.toml` and `.security-ignore.toml`. Other files that can change a gate's
result (`ppe/`, `tools/ppe_stage_node.py`, `tools/record_capacity.*`, `uv.lock`,
`pyproject.toml`) and `deploy/` are the overseer's to judge and to hold.

**The `overseer-approval` status.** The maintainer's approval alone satisfies both the team rule
and the one-approval count, so GitHub doesn't require the overseer's review. This status shows
whether it happened. Its contract:

- **Name:** `overseer-approval`, a commit status on the pull request's head.
- **Posted by:** the overseer's App, from the overseer's runner, by code and never by the model;
  never a workflow. If it is ever required, the ruleset would accept it only from that App, so a
  workflow job of the same name wouldn't count (GitHub docs; untested here). The App needs
  *Commit statuses: read and write*.
- **Escalated** means any overseer review on the pull request ever started `Escalation hold:` (a
  dismissed one still counts), or it comes from a fork.
- **A decision** is a review in state `APPROVED`, `CHANGES_REQUESTED` or `DISMISSED`. A
  `COMMENTED` review, such as the one an inline reply creates, and a pending one are ignored. An
  account's **latest decision** on a head is its newest decision on that commit, and a newer one
  supersedes all older ones. A dismissed review is still the latest decision, so it doesn't bring
  back an older one, but it is neither an approval nor a request for changes. The one exception is
  an overseer's `Escalation hold:`, which counts as a hold dismissed or not.
- **Passes, not escalated,** only when the overseer's latest decision on the current head is an
  approval that names it.
- **Passes, escalated,** only when the maintainer's latest decision on the current head is an
  approval, and the overseer's latest decision **on that head** is an approval or an
  `Escalation hold:`. The overseer posts a hold only when its review is complete and the maintainer's decision
  is all that is left; anything to fix is sent back instead. So the hold records the completed
  review, and no formal approval is needed from the overseer. The existing release helper
  dismisses the hold after the maintainer approves that head. That a dismissed review still shows
  its commit and text is untested.
- **Otherwise it doesn't:** a new push has no status; a missing or incomplete review, or a head
  shared by two open pull requests into `main`, leaves it pending; an error replaces an earlier
  pass with a failure.
- **Refresh:** every 2 minutes, apart from the overseer's review cycle, so it turns green, or is
  taken back, that soon after a review changes.
- **If the runner is down,** nothing is posted and a posted status stays as it was. After a
  restart it is recomputed from the reviews.
- **Limits:** a status belongs to a commit, not a pull request. A second pull request on an
  approved commit shows its pass until the next run, and with the runner down that has no upper
  bound. And the overseer's model and the worker run under the same user account as the App key,
  so this stops workflows and accidents, not a process that reads the key.

**It is not a required check.** It becomes one only after a test shows that a pass for one pull
request can't satisfy another's outstanding review, with the runner up and down. A commit status
as designed here can't show that, so this needs a mechanism tied to the pull request, which is not
designed yet. Until then the native rules are what block a merge, the overseer's hold among them,
and the maintainer approves only after the overseer's review of that head is complete: an
approval or an `Escalation hold:`. Requiring it would also need the overseer
to review every pull request into `main`, including Dependabot's, forks' and ones from other
sessions; today it reviews only the worker's.

**Fork intake** (not built; from #512 on, a fork's pull request is refused and waits until it
is, and the maintainer isn't asked to stand in. Until #512 merges, today's `private-terms`
still scans a fork and can pass it; the repository has had none). **Decided:** intake takes no
fork that changes a path under the team rule, because that rule requests the maintainer as soon
as the pull request opens: it stays refused, and the overseer says so to the contributor; reply
to overrule. **Decided:** nothing is imported. The fork's own pull request
is what gets reviewed, scanned and merged, so its commits never become a branch here, and what
merges is the approved head; reply to overrule. In order:

1. The overseer's runner queues fork pull requests too. It reviews the head as data (Git
   objects, running none of it), covering safe execution of everything the workflows run; a
   change under `.github/` or another team-rule path ends here.
2. Findings go to the contributor as *request changes*. The maintainer isn't asked while any
   are open. A new push starts again here.
3. On a clean head, the overseer's App approves the fork's held workflow runs (the setting in
   section 6), so this is no request to the maintainer. They run on single-use runners with a
   read-only token and no secret. A failed check goes back to the contributor.
4. With every required check but `private-terms` green, the overseer posts its `Escalation hold:` and requests the maintainer. This
   is the one time he is asked, and he approves that head.
5. The overseer's App sees the approval and closes and reopens the pull request. **Decided:**
   not a re-run, which would use the workflow and code of the first event and stops after 30
   days; reply to overrule. The two calls can be interrupted, so before closing, the App records the
   intent in a fixed-text comment naming the head. On every pass, and after a restart, it looks for
   an intent with no completed reopen, among closed pull requests too, trusting only its own comment.
   One still open with no close after the intent gets the checks below, then the close and reopen.
   It reopens one only if the App itself was the last to close it, so a pull request the contributor
   or maintainer closed stays closed. It rechecks the head and both approvals: if they stand, the
   scan runs; if not, the reopened pull request starts again at step 1. If GitHub refuses the reopen
   (the branch was deleted or force-pushed), the overseer says so to the contributor.
   The new run of the workflow, from `main`, doesn't take the App's word: `private-terms-source`
   (`pull-requests: read`) passes a fork only if the pull request's current head is the event's
   head, the overseer's latest decision on it is an approval or an `Escalation hold:`, and the
   maintainer's latest decision on it is an approval. Then the scan reads that head as Git
   objects, with `main`'s scanner.
6. Green, the release helper dismisses the hold (on a fork it waits for this check) and the pull request merges under the ruleset,
   with no bypass. On a match the overseer closes it, giving only the fixed line. Nobody has to
   act; the encrypted report is there if the maintainer wants it.

What protects the secret: it reaches a run only for a head that passed both reviews, so a
contributor can't use pull requests to probe the term list, and no fork code runs in a job that
holds it. No fork is scanned without the maintainer, because without his approval
`private-terms` stays red. No manual scan or push is asked of him.

That approval must also hold until the merge. A green `private-terms` stays on the head if his
approval is then dismissed, and on an unrestricted path the ruleset's one approval need not be
his, so nothing above blocks the merge again. Intake needs a control that does: a fork's pull
request can't merge without his current approval of that head, also when another eligible
approval is present. It is not designed yet. **Intake stays disabled until the pilot proves
one.**

Needed before it is enabled, none of it tested: the old `ci-change-gate` is gone (section 10);
the maintainer gets no review request before step 4, which needs `CODEOWNERS` narrowed, and a
test that the team rule requests nobody when the pull request opens (if it does, intake isn't
enabled); the overseer's App gets *Actions: read and write*, which also lets it dispatch,
cancel and disable workflows; that App can approve a fork's held runs, the new ones after a
reopen included; a reopen by the App keeps both approvals and starts the run, whose check
replaces the refusal on the fork's head; and the release helper learns the fork rule. The
change that builds it updates SPEC REQ-63 (which #512 writes as "a fork is not scanned"),
§7.9 and ADR-001 T17.

**A pull request the maintainer authors** can't be approved by its author. With one person in the
team, one that touches the team rule's patterns can't merge without a bypass. Such changes are opened by
a bot.

**The overseer as approver.** Its identity is separate from the author's. Its approval counts on
`main` and never on `ppe` or `prod`, which require the code owner. No review, or an incomplete
one, means no approval. Its review is the record.

`CODEOWNERS` stays `*` for now. It also requests the maintainer on ordinary pull requests, so it
is narrowed later, only after test promotions show that `ppe` and `prod` still need the
maintainer without it.

## 4. Mutation

*Starting settings, to be measured, not design:*

| Variable | Start | Why |
| --- | --- | --- |
| `ENGSYS_MUTATION_SHARDS_PER_JOB` | 4 | from the VM's CPU and memory, until measured |
| `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB` | 4 | GitHub's Linux runner for public repositories |
| `ENGSYS_MUTATION_MAX_JOBS` | 2 | keeps today's 8 shards |
| `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD` | 150 | today's shard size |

As the guidance says: shards are mutants over the minimum, rounded down, at least one and at most
shards per job times the maximum jobs; jobs are shards over shards per job, rounded up. So 2,000
mutants make 8 shards in 2 jobs, not 13. Every mutant is in exactly one shard. No mutants means a
verified empty plan and no job; each shard has its own workspace, and shards that share a job
need a cap on mutmut's child processes (it starts one per CPU by default; the host pool that
did both, removed in #490, is in git history). The planner and the
merge run `main`'s code, and the merge checks that every planned mutant has exactly one result
from this run and attempt. `tools/ci/mutation.py` changes to match: it rounds up and has fixed
limits today.

The plan is computed from Git objects by `main`'s planner, in a job that never ran the pull
request's code (true while `ci.yml`, a restricted path, is unchanged: a pull request's own copy of it runs), and coverage thresholds are read from `main` (planned; until then, from the test merge,
section 3). The results themselves still come
from jobs that ran that code: in-job coverage and mutation gates catch mistakes, not attacks.
Review is what stops those. A result collector isolated from the tests, which the mutation
contract requires before a score authorizes anything, is not designed yet.

A full-scope run on `main` is scheduled weekly on the code lane and reported apart from the
diff-scoped score, as the contract (engsys's `docs/mutation.md`) asks.

A pull request's score only gates its merge. Promotion reads the push run's conclusions, which
include tests and `mutation` from jobs that ran the code, and the guidance says such a result is not
evidence for a later trust decision until it is collected apart. **Decided:** the collector isn't a
prerequisite for the promotion App, because the App takes those conclusions only as proof that the
run for that commit finished green, never as authorization; reply to overrule. What authorizes a
promotion is the maintainer's approval, of a commit that passed review on `main`. The release build
reads the tagged commit's results the same way; there the authorization is the `release`
environment's approval (section 7).

A shard may get a
fraction of the cores it has today, so REQ-61's time limit is measured again, and every VM job's
timeout stays below the VM's lifetime less its idle time.

## 5. Fallback

engsys builds and runs the monitor as a shared component; its permissions, configuration,
down conditions and restart procedure are in the guidance's "The monitor" section. Seriatim
provides the five things it asks of a repository:

| Asked of the repository | Seriatim |
| --- | --- |
| public | yes |
| the monitor's App installed | the owner installs it |
| a guard that reads both fallback variables, with the two hosted settings | section 6 |
| check jobs that pass on GitHub-hosted runners | shown for `ppe` and the Windows and macOS jobs, which run there today, and for the Linux checks before they moved to the VM pool. New jobs (the data-only lane, `mutation-plan`, `Threshold changes`) are unproven. `deploy` keeps its dedicated runners and has no fallback |
| check workflows the monitor may restart | `ci.yml`, `data-checks.yml`, `main-checks.yml`, `record-capacity.yml` |

No release, deployment or promotion workflow is on that list (`ppe-mirror`, `release`,
`deploy`, `promotion-source`). `private-terms.yml` isn't on it either: its jobs are GitHub-hosted
on every event (section 6), so none waits for a pool. The canary is engsys's.

| Variable | Written by | Meaning |
| --- | --- | --- |
| `ENGSYS_FALLBACK` | the monitor | a pool is down |
| `ENGSYS_FALLBACK_FORCE` | the maintainer | use GitHub regardless; the monitor never touches it |

The VM canary passing also gates moving `ppe` there, with its own run of `ppe`. If the
monitoring host is down nothing fails over; the maintainer accepts that.

## 6. Repository setup

| Item | Seriatim |
| --- | --- |
| Actions variables | the two host-pool and two VM-pool names; `ENGSYS_HOSTED_LABEL` (an exact image); the four mutation variables. Retire the old runner-routing variables; `runner_route.py` is removed (#490) |
| Runner groups | host group: each of `data-checks.yml` and `main-checks.yml` listed exactly at `main`; never reusable; each host job fails on an unexpected event. VM group: this repository, all workflows |
| VM pool enrollment | done |
| Apps | VM registrar and monitor App (engsys's); the overseer's App (section 3); promotion App (section 8) |
| Rulesets | section 3; `ppe` and `prod` as below; `promote-branches` moves its one bypass actor from the worker's App to the promotion App; creation, update and deletion of `v*` tags restricted (*in place*) |
| Code owners | `CODEOWNERS` names the maintainer for everything (*in place*) |
| Actions settings | fork approval for all external contributors, **confirmed before the guard lands**; an Active policy naming each file by exact path with exactly its events: `pull_request_target` for `data-checks.yml`, `promotion-source.yml`, and `pull_request_target` and `push` for `private-terms.yml`; no secrets or write tokens for forks |
| Secrets | release credentials in environments with required reviewers. `PRIVATE_TERMS` moves from a repository secret to an environment limited to `main`, without reviewers. That limits the branch, **not the workflow** (below) |

**`private-terms` jobs.** A first job with no secret and no environment refuses a fork. The scan
job needs it and names the environment. The required check `private-terms` is a third job that
runs with `if: always()` and requires `success` from both, so a skipped scan fails it. All three run
GitHub-hosted on every event: the guard publishes no `code-runner` on `pull_request_target`, and a
hosted run needs no route, fallback or restart. The scan is on the VM pool today, so the change that
moves it updates SPEC §7.9's runner group row and ADR-001 T17.

**Who can read `PRIVATE_TERMS`.** An environment's branch rule matches the run's ref, and nothing
in it names a workflow. So **any** workflow that runs on `main` and names the environment gets the
secret, whatever its event; the Actions policy limits events per file, not environments. The trust
boundary is the workflow files on `main` and the scripts its jobs run, and the control is their
review: the team rule requires the maintainer for `.github/**`, `tools/ci/**` and `ci/gates.toml` (in place before
the secret moves, section 8), and the overseer reviews them. Before the real value moves in, a dummy
secret under **another name**, read by a separate probe step, tests the boundary, so the live scan
keeps its terms. The repository secret is deleted once the real value has moved and been used.

| Run that names the environment | Must |
| --- | --- |
| a `push` workflow on another branch | be refused |
| a `pull_request` workflow from a branch here | be refused |
| `private-terms.yml` on `pull_request_target`, into `main`, `ppe` and `prod` | get the secret |
| a second, temporary workflow merged to `main` | get the secret: the recorded limit |

That GitHub behaves so is untested until then.

**Promotion.** A check that only the promotion App can post (`promotion-verified`, not the name of
the `promotion-source` job) verifies the head repository, the source commit on `main`, and that
commit's push evidence: the run, attempt and every expected job of `ci`, `Main checks gate` and
`private-terms`. The evidence is each run's **latest** attempt. For `prod` the commit is `main`'s tip. A `promote/ppe-*` commit has its own SHA,
so the App checks that its tree equals its source commit's and that the source is on `main`.

The App's check adds to today's checks and replaces none of them (SPEC §7.8). `promotion-source` still
requires a `ppe` candidate to sit on the current `ppe` tip and its `.github/` tree to equal current
`main`'s, and `deploy.yml` checks that tree again. So `main` moving on makes a `ppe` candidate
stale when it changes `.github/`; it is then rebuilt from a newer `main` commit. This narrows SPEC §7.8 and §7.9, which let any branch into `ppe` today; the SPEC change ships with the App. Only the App creates
`promote/*` branches, and it opens the promotion pull request and enables auto-merge, so the
maintainer is never its author. It re-checks when the target branch or `main` moves.

**A re-run moves no branch.** A source run can get a new attempt, and fail, after
`promotion-verified` went green. So the App records the attempt of each run it used, and compares it
with the latest one every 2 minutes for each open promotion pull request. On a newer attempt it sets
its check back to in progress, and recomputes it when the attempt completes. It polls because a
re-run sends no `workflow_run` `requested` event. Until the next poll, or while the App is down, the
old pass stays usable, so the deployer's final check also requires the latest attempt of every
source run to have succeeded, and refuses otherwise. For a release, `publish` repeats that check for
the tagged commit after its environment approval, which can wait for days, and before it attests or
publishes. A test re-runs and cancels the source run while `publish` waits: it must refuse.
Neither `deploy.yml` nor `release.yml` makes such a check today.

**A stale `ppe` candidate can still merge.** A `.github/` change on `main` moves neither the
candidate's head nor `ppe`, so a green `promotion-source` or `promotion-verified` stays usable until
something re-checks it, and nothing does so atomically. There is no merge-time guarantee. The
enforcement point is `deploy.yml`, which refuses a merged tree whose `.github/` differs from
`main`'s, before it deploys. `ppe` has then moved but nothing was deployed; recovery is a new
candidate from a newer `main` commit, built on the new `ppe` tip. A `prod` candidate is `main`
itself, so its head moves with `main`. Before the App's check is required, a pilot case proves this:
let the App open a `ppe` candidate and its checks go green, stop the App, merge a `.github/` change
to `main`, then merge the candidate. The deploy must refuse. Once the App is running again, the
candidate it rebuilds must deploy.

`ppe` and `prod` require the check, dismiss stale approvals, require
approval of the last push, and block direct pushes, force pushes and deletion, with no bypass
actor (as today); the deployer verifies the evidence before it runs. That the maintainer's
approval still counts on a `prod` pull request whose head they pushed to `main` is untested
(a prerequisite below).

**PPE before production.** REQ-70 stays: before approving the `prod` pull request, the maintainer
confirms that its exact `main` commit was deployed to `ppe` and passed the smoke test. If `main`
has advanced, the `ppe` deployment and smoke test are repeated for the new commit first.
Automating that check stays deferred (SPEC §7.7), so nothing mechanical enforces it.

**One pull request deploys.** A release to production is one pull request into `prod`. The
maintainer's approval is the only one: the pull request then merges by itself, the update to
`prod` starts the deploy runners on the servers, and they deploy. `ppe` works the same way.
Iterative work reaches the maintainer only when the overseer or human proxy judges it risky; a
deployment always does.

**This replaces a control that is in place:** the maintainer's approval as required reviewer of the
`ppe` and `prod` environments. The approval of the promotion pull request takes its place, and the
environments keep their branch restriction. The reviewers are removed only after all of these are
built and tested on each branch:

| Prerequisite | Test |
| --- | --- |
| the ruleset requires the maintainer's approval of the last push, dismisses stale ones, and has no bypass | an unapproved promotion can't merge; a push after approval blocks it again; a direct push is refused |
| the maintainer can complete a `prod` promotion when they were the last to push its head | with a `main` tip the maintainer pushed (for example by merging its pull request), the App opens `main` → `prod` with auto-merge off, the other required checks are green, and the maintainer approves: GitHub must offer the merge (don't press it) |
| `promotion-source` and `promotion-verified` are required | a fork, a wrong source branch and a commit without evidence are each refused |
| only `deploy.yml` on that branch reaches its deploy runners | a throwaway workflow on another branch that asks for the runner gets none |
| `deploy.yml` checks the merged pull request as today | a run for a commit that didn't come from one is refused |
| the stale-candidate case above (`ppe` only) | as above |
| a newer source attempt is honoured, with no branch moved | with a green candidate, re-run all jobs of the source `ci` run and cancel it: `promotion-verified` goes pending, then red. Repeat with the App stopped and merge: the deploy refuses |

If GitHub blocks the maintainer's own approval in that case, the rollout stops there and the
environment reviewers stay. A `promote/prod-*` branch that the promotion App pushes, so that the App
is the last pusher, would then be designed and tested before the removal is tried again.

The pull request that removes the reviewers also updates SPEC §7.8 (REQ-70, which names the
environment approval) and §7.9's `ppe` and `prod` environment row, and ADR-001 D16, T17 and T21.
Automatic merge on approval is part of the same build.

**Release.** The release build verifies the tagged commit's CI evidence; publishing is behind an
environment with required reviewers (*in place*) that names the maintainer, with environment
bypass turned off; `v*` tags are restricted from update and deletion as well as creation (*in place*);
`ppe-mirror` dispatch is restricted.

**The host runner stays stopped** until all of these hold:

- the runner group restriction and the data-only lane are in place;
- the tools lockfile, gate settings and every other host input are under the team rule
  (section 3);
- a job under the runner's real identity is shown unable to reach the listener's credentials,
  other workspaces and host services.

## 7. Exceptions

| Exception | Reason | Replacement control |
| --- | --- | --- |
| Restricted paths use a team's required review, not `CODEOWNERS` and code owner review on `main` | `CODEOWNERS` stays `*` for promotions | the team rule; the overseer's holds |
| `private-terms` gives a secret to a `pull_request_target` job, outside the lane | it must run before a same-repository pull request merges | the secret in an environment limited to `main` (section 6); for a fork, refused until the overseer and then the maintainer have approved the head (fork intake, section 3); scanner from `main`; pull request read as Git objects; one fixed public line, not even a count |
| `PRIVATE_TERMS` is limited by branch, not by workflow | GitHub's environment rules name no workflow | the team rule and the overseer's review on every `.github/` and `tools/ci/` change to `main` (section 6) |
| `gitleaks (branches)` is GitHub-hosted on every event | a lone push queued through a long pool outage could go unscanned | single-use; it gates nothing |
| `deploy` runs on a persistent runner from `ppe` and `prod` | interim deployment (SPEC §7.8) | its own runner, runner account and group per environment, apart from the data lane's, restricted to `deploy.yml` on that branch; the maintainer's approval of the promotion pull request |
| Promotion and release require job conclusions, `mutation` among them, that no isolated collector gathered | none is designed; today's `prod` rule also rests on the checks `main` passed | review on `main`; the maintainer's approval of the promotion pull request, or of the `release` environment; no score authorizes anything (section 4) |
| `ppe` is promoted from a `promote/ppe-*` branch, not `main` itself | the branch is built from a commit on `main` | the App check compares its tree with that commit's |
| `release` is hosted only | installers refuse other attestations (REQ-68a) | GitHub-hosted |
| `ppe` stays hosted until a VM canary passes | its one VM run lost its runner, cause unknown | single-use either way |
| Windows and macOS jobs are hosted | no such runners of ours yet | single-use. Real machines later need their own design |

## 8. Order of work

*Step 1 is done (2026-12-29).* The team rule blocked a change under `tools/ci/`, an ordinary
change did not need the team, and a new push dismissed an approval. The pilot's hold and
two-pull-request cases were not run: a hold is still unproven.

`ci-change-gate` fails every pull request that changes `.github/` or `tools/ci/`, so the team
rule that replaces it comes first.

1. The approval pilot, steps 1 to 4 (section 10): owner settings only, no pull request. Also
   the owner's settings: fork approval confirmed, variables. Then one pull request, mergeable
   under the team rule, deletes the `ci-change-gate` workflow and script and updates SPEC §7.9
   (which requires it by name, with its bypass, and code owner review on `main`) and the
   matching ADR-001 and TD references.
2. *Built in #510, not yet merged:* `test-linux` with the coverage step; mutation after it.
3. The fork refusal in `private-terms` (#512); then its environment, job split and move to
   GitHub-hosted.
4. The guard; an exact hosted image, after the VM image has moved to the same release; step
   conditions on `runner.os`.
5. The gate settings file and `Threshold changes` with its test (section 3). The data-only lane,
   its policy and hostile-input tests; a trial fork pull request; then the checks cutover
   (section 3); then the owner adds the host inputs to the team rule, and, once section 6's
   conditions hold, the host runner.
6. Promotion App, taking over `promote/*` from the worker's builder; deployment branch rules,
   release evidence. Then automatic merge on approval and the prerequisite tests (section 6);
   only then the pull request that removes the environments' reviewers and updates SPEC and
   ADR-001.
7. The overseer status, narrowing `CODEOWNERS`, then fork intake and its tests (section 10).
8. Mutation layout.
9. engsys's monitor: its App installed; alert only for a week, then act.

## 9. Where the guidance still doesn't fit

1. **How restricted paths are enforced.** The guidance lists them in `CODEOWNERS` with code
   owner review on `main`. Seriatim uses the ruleset's team rule, with the same effect.
2. **What promotion accepts as evidence.** The guidance keeps a result from a job that ran the code
   out of later trust decisions until it is collected apart. No such collector is designed
   (sections 4 and 7).

A tag release (`release.yml`) keeps its environment approval: it publishes with a release
credential, and no pull request stands in for a tag push.

## 10. Approval pilot

### Rollout, in order

Steps 1 to 4 come first; 5 to 7 wait (section 8). Only the maintainer changes teams, rulesets and App permissions. Labels marked † are not given
by GitHub's docs and are untested: check them on screen.

1. **Team and path rule.**
   1. `https://github.com/orgs/thurlow-research/teams` → **New team** → name
      `seriatim-maintainers` → **Create team**. On the team's page, **Members** → **Add a
      member**† → yourself.
   2. Repository → **Settings** → **Collaborators & teams** → **Add teams** → the team → role
      **Write**† → add.
   3. **Settings** → **Rulesets** → `main` → under *Require a pull request before merging*, the
      required-reviewers option† → **Reviewer:** the team; file patterns `.github/**`,
      `tools/ci/**` and `ci/gates.toml`; 1 approval → **Save changes**.
2. **Dismissals.** Same ruleset and section → restrict who can dismiss pull request reviews† →
   add yourself and `seriatim-overseer` → **Save changes**. If the App can't be added, stop:
   the overseer couldn't release its holds.
3. **Test the native rules** (first table below). No fork and nothing from #512 is needed. The
   old gate is still required and also fails a change under `.github/` or `tools/ci/`, so read
   the merge box for **which** rule blocks: a case passes only if the rule named in the table is
   listed as unmet, and clears when it is met even while `ci-change-gate` stays red. Where the
   table names no rule, the case passes if `ci-change-gate` is the only unmet one.
4. **Remove the old gate,** once step 3 passes. Ruleset `main` → *Require status checks to
   pass* → remove `ci-change-gate` → **Save changes**. From here on the maintainer approves only
   after the overseer's review of that head is complete (an approval or an `Escalation hold:`),
   since nothing enforces that. #512 and later `.github/` changes then merge normally.
5. **The overseer status,** shown but not required (section 3).
   1. Its code, which lives with the overseer's tooling and not in this repository, is reviewed,
      installed and tested.
   2. `https://github.com/organizations/thurlow-research/settings/apps/seriatim-overseer/permissions`
      → *Repository permissions* → **Commit statuses: Read and write** → **Save changes**.
   3. `https://github.com/organizations/thurlow-research/settings/installations` →
      `seriatim-overseer` → **Configure** → review and accept the new permission†.
   4. Run the native-rule tests again. Do **not** add `overseer-approval` to the required checks.
6. **Narrow `CODEOWNERS`.** First give the `ppe` and `prod` ruleset the team as required
   reviewers for every file, and prove with a test promotion into each that touches no restricted
   path that it is blocked without the maintainer.

7. **Fork intake** (section 3): build and install it, run the fork tests (second table) with
   intake limited to the test account, then enable it.

### Tests

Throwaway pull requests opened by the worker's App, titled `pilot test: …`, changing only a
comment, with auto-merge off. Nobody presses merge; read whether GitHub would allow it, then
close them.

| Throwaway pull request | Rule that blocks | Step 3 (native rules) | Step 5 (with the status) |
| --- | --- | --- | --- |
| Changes a comment under `tools/ci/` | the team rule | the team is requested; blocked until it approves | the status is green after the overseer's review |
| An ordinary change | the one-approval count | the overseer's approval is enough | the same, and the status is green |
| Escalation with nothing to fix: a comment under `deploy/` | the overseer's *request changes* | held; blocked even with an approval; released after the maintainer approves | the status is pending while held; after the maintainer approves, the hold is dismissed and the status turns green with no approval from the overseer |
| A push after approval | stale dismissal and last-push approval | approvals dismissed; blocked | and no status on the new head |
| Restricted path, approved only by the maintainer | none | **would merge**: the known gap | the same, with the status pending |
| Two pull requests into `main` on one commit, one approved | each one's own reviews | each needs its own review | pending after the next run; before it, or with the runner stopped, the pass shows on both (why it isn't required) |

The overseer must be told, before the tests, not to merge a `pilot test:` pull request, and not
to approve one titled `pilot test: unreviewed` (used for the maintainer-only case).

Fork tests (step 7; they need a second account). Read the named rule, not just that merging is
blocked:

| Fork pull request | Must show |
| --- | --- |
| Just opened | `private-terms` refused; no review request to the maintainer |
| With a finding | *request changes* to the contributor; still no request |
| Clean | the overseer approves the held runs; after CI, its `Escalation hold:` and the request |
| Maintainer approves | the scan runs on that head, the check turns green, the hold is dismissed, and merging is offered |
| Closed and reopened before his approval | still refused |
| The overseer's runner stopped between its close and reopen | on restart it reopens, rechecks, and the scan runs once |
| The runner stopped between the intent comment and the close | on restart it closes and reopens, and the scan runs once |
| Closed by the contributor after his approval | stays closed |
| Changes a team-rule path | the overseer tells the contributor it isn't taken; it stays refused |
| Opened before intake was installed | the reopen after approval runs the current workflow and passes |
| Push after his approval | refused again on the new head; the approval dismissed |
| His approval dismissed after the hold is released, another eligible approval present | merging is blocked |

### Measures

Kept weekly for the pilot:

- **Asked:** pull requests where the team or a hold requested the maintainer.
- **Needed:** of those, the ones the maintainer marks `needed` when approving, meaning the change
  deserved a person.
- **Bypasses:** every merge by ruleset bypass, with its reason. The target is none.
