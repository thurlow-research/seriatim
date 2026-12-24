# How Seriatim follows the engsys CI/CD guidance

Status: **proposed**, for review beside engsys's guidance (`docs/ci-cd.md`, engsys PR #39, at
commit `d11dba1` and the reviews of both). What runs today is in `docs/CI-CD.md`,
added by pull request #510. Unless marked *built* or *in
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
| `private-terms-source` (refuses a fork on PRT; passes on push) | control | `private-terms.yml` | PRT, push | hosted |
| `private-terms-scan` | holds a secret (section 7) | `private-terms.yml` | PRT, push | code |
| `private-terms` (the required check over the two) | control | `private-terms.yml` | PRT, push | hosted |
| `Main checks gate` | control | `main-checks.yml` | push to `main`, weekly, dispatch | hosted |
| `private-terms-maintainer` (section 7; advice only, not a required check) | holds a secret | its own, manual | dispatch | hosted |
| `promotion-source` | control | `promotion-source.yml` | PRT into `ppe`, `prod` | hosted |
| `package-build`, `typecheck` | code | `ci.yml` | PR, push | code |
| `test-linux`: tests, then the *coverage step* | code | `ci.yml` | PR, push, weekly | code |
| `mutation-plan` (after `test-linux`; never runs the pull request's code) | code, logic from `main` | `ci.yml` | PR, push, weekly | hosted |
| `test` (Windows, macOS) | code | `ci.yml` | PR, push | hosted |
| `ppe` | code | `ci.yml` | PR, push | hosted until a VM canary passes (section 7) |
| `test-quality-types` | code | `ci.yml` | PR | code |
| `mutation-shard` (several shards each) | code | `ci.yml` | PR, push, weekly | code |
| `mutation` (merge), `mutation-report`, `td-test-ids` | report reader, logic from `main` | `ci.yml` | PR, push (`mutation` also weekly) | hosted |
| `ci` | control, the code lane's gate | `ci.yml` | PR, push, weekly | hosted |
| `checksums`, `record` (Linux) | code | `record-capacity.yml` | PR (paths), dispatch | code |
| `record` (Windows, macOS) | code | `record-capacity.yml` | PR (paths), dispatch | hosted |
| `plan`, `mirror` (`ppe-mirror`) | release | `ppe-mirror.yml` | push to `main`, restricted dispatch | hosted |
| `build`, `publish` | release | `release.yml` | protected `v*` tags | hosted |
| `deploy` | release | `deploy.yml` | push to `ppe`, `prod` | dedicated (section 7) |

The `security` and `secret-scan` workflows go away into `data-checks.yml` and `main-checks.yml`.
Jobs that run code stay on single-use runners on **every** event, `main` included (section 7).
Job names are unique across workflows: a `main-checks.yml` job ends in `(main)`, and each
`pip-audit` job names its platform. `record-capacity.yml` is a tool run, filtered by path: it is
in no gate and isn't required.

*Built in #510, not yet merged:* coverage is a named step of `test-linux`; `test` is Windows and macOS only; mutation
starts only after `test-linux` passes.

## 2. The data-only lane

Every job in `data-checks.yml` meets the rules the same way:

| Rule | How |
| --- | --- |
| 1. workflow from `main` | PRT, with a concurrency group per pull request that cancels superseded runs |
| 2. tools from `main` | `trusted/` checked out at the workflow's commit; packages only from `main`'s hash-pinned tools lock (section 3), no project installed; binaries checksum-pinned |
| 3. settings from `main` | passed explicitly, discovery off (table below) |
| 4. inert files | no checkout action: fetch the commit into a fresh repository with `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`; refuse modes 120000 and 160000 from `git ls-tree -r`; write regular files only, without filters, text conversion or LFS; check again for links |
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
until it merges. These jobs read the pull request's head commit, not its test merge.

## 3. Gates and review

| Event | `Data-only gate` expects | `ci` expects |
| --- | --- | --- |
| PRT | every job of `data-checks.yml` | (not run) |
| PR | (not run) | `Route (code)`, `package-build`, `typecheck`, `test-linux`, `test`, `ppe`, `test-quality-types`, `mutation-plan`, `mutation`, `td-test-ids`; `mutation-shard` when the plan has mutants |
| push to `main` | (not run) | the same without `test-quality-types` |
| weekly (full-scope mutation) | (not run) | `Route (code)`, `test-linux`, `mutation-plan`, `mutation-shard`, `mutation` |

A gate runs with `if: always()` and requires `success` from every expected job and matrix entry:
failed, cancelled, skipped or missing fails it. The one skip allowed is `mutation-shard` after a
verified empty plan. `mutation-report` never gates. `private-terms` and `promotion-source` are
required checks of their own. `Main checks gate` expects every job of `main-checks.yml`; the
promotion App verifies it for the commit `ppe` or `prod` takes.

Ruleset changes, all the owner's: add `Data-only gate`; remove `gitleaks`, `security` and `ppe`. The
approval changes have their own order (section 10).
The new lane is tried with a real pull request from a fork before it is required; a dispatch
run doesn't prove it.

A gate's name can be imitated by another workflow, so gates stop mistakes; review stops attacks.

**Review.** The overseer approves every pull request into `main`. The maintainer is added on
top, only for restricted paths and escalations. A release into `ppe` or `prod` always needs the
maintainer. Changes that weaken or remove a gate, change deployment or promotion, change
repository settings or rulesets, or cut a release are escalations
([ruling A](https://github.com/thurlow-research/seriatim/issues/227#issuecomment-7646319943)).
The bypass is for emergencies only. No rule sends the maintainer anything else: human attention
is the scarcest resource.

| Control | What it does | State |
| --- | --- | --- |
| Team rule on `main` (*required reviewers*) | the maintainer's approval for `.github/**`, `tools/ci/**` and, before the host runner starts, the other host inputs (below). In a public repository these run in trusted jobs, so a malicious change there is the main risk | owner to add |
| Overseer's hold | an escalation: a *request changes* review starting `Escalation hold:`, plus a review request to the maintainer. Released when the maintainer approves the head | *in place*, not yet exercised |
| Fork hold | the overseer holds **every** pull request from a fork, because a path rule can't catch a malicious change elsewhere, such as in `uv.lock` | to build: the overseer reviews only the worker's pull requests today |
| Restricted dismissals | only the maintainer and the overseer's App can dismiss a review | owner to set; that GitHub accepts an App there is untested |
| `overseer-approval`, a required status from the overseer's App | makes the overseer's approval mandatory (below) | to build |
| `CODEOWNERS` `*` | the maintainer on every `ppe` and `prod` pull request | *in place* |

Every file that decides what the host runner installs or runs, or how its checks judge, joins the
team rule's patterns **before that runner starts**: the data lane's tools lockfile and gate
settings, each in its own file apart from `uv.lock` and `pyproject.toml`, its scripts and
baselines, `.gitleaks.toml` and `.security-ignore.toml`. Other files that can change a gate's
result (`ppe/`, `tools/ppe_stage_node.py`, `tools/record_capacity.*`, `uv.lock`,
`pyproject.toml`) and `deploy/` are the overseer's to judge and to hold.

**The `overseer-approval` status.** Without it the maintainer's approval alone would satisfy both
the team rule and the one-approval count. Its contract:

- **Name:** `overseer-approval`, a commit status on the pull request's head.
- **Posted by:** the overseer's App, from the overseer's runner, by code and never by the model;
  never a workflow. The ruleset accepts it only from that App, so a workflow job of the same name
  doesn't count (GitHub docs; untested here). The App needs *Commit statuses: read and write*.
- **Passes only when** the overseer's latest review approves the current head and names it, and,
  if the pull request was escalated, the maintainer's latest review approves that same head.
  Escalated means any overseer review on it ever started `Escalation hold:` (a dismissed one still
  counts), or it comes from a fork.
- **Otherwise it doesn't:** a new push has no status; a missing or incomplete review, or a head
  shared by two open pull requests into `main`, leaves it pending; an error replaces an earlier
  pass with a failure.
- **Refresh:** every 2 minutes, apart from the overseer's review cycle, so it turns green, or is
  taken back, that soon after a review changes.
- **If the runner is down,** nothing new passes and pull requests wait. Restart it: the status is
  recomputed from the reviews, so nothing is lost. Only in an emergency does the maintainer merge
  by bypass, and records why.
- **Limits:** a status belongs to a commit, so a second pull request on an approved commit shows
  its pass until the next run, up to 2 minutes. And the overseer's model and the worker run under the same user
  account as the App key, so this stops workflows and accidents, not a process that reads the key.
  A separate account for the runner's code closes that.

**Before it is required,** the overseer must review every pull request into `main`, including
Dependabot's, forks' and ones from other sessions. Today it reviews only the worker's, so the
others would wait forever.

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

As the guidance says: shards are mutants over the minimum, rounded down, at least one; no mutants
means a verified empty plan and no job; each shard has its own workspace. The planner and the
merge run `main`'s code, and the merge checks that every planned mutant has exactly one result
from this run and attempt. `tools/ci/mutation.py` changes to match: it rounds up and has fixed
limits today.

The plan is computed from Git objects by `main`'s planner, in a job that never ran the pull
request's code (true while `ci.yml`, a restricted path, is unchanged: a pull request's own copy of it runs), and coverage thresholds are read from `main`. The results themselves still come
from jobs that ran that code: in-job coverage and mutation gates catch mistakes, not attacks.
Review is what stops those. A result collector isolated from the tests, which the mutation
contract requires before a score authorizes anything, is not designed yet.

A full-scope run on `main` is scheduled weekly on the code lane and reported apart from the
diff-scoped score, as the contract (engsys's `docs/mutation.md`) asks.

A pull request's score only gates its merge; promotion relies on the push run. A shard may get a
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
| jobs that pass on GitHub-hosted runners | every job runs there today |
| check workflows the monitor may restart | `ci.yml`, `data-checks.yml`, `main-checks.yml`, `record-capacity.yml` |

No release, deployment or promotion workflow is on that list (`ppe-mirror`, `release`,
`deploy`, `promotion-source`). The canary is engsys's.

| Variable | Written by | Meaning |
| --- | --- | --- |
| `ENGSYS_FALLBACK` | the monitor | a pool is down |
| `ENGSYS_FALLBACK_FORCE` | the maintainer | use GitHub regardless; the monitor never touches it |

The VM canary passing also gates moving `ppe` there, with its own run of `ppe`. If the
monitoring host is down nothing fails over; the maintainer accepts that.

## 6. Repository setup

| Item | Seriatim |
| --- | --- |
| Actions variables | the two host-pool and two VM-pool names; `ENGSYS_HOSTED_LABEL` (an exact image); the four mutation variables. Retire the old runner-routing variables and `runner_route.py` (#490) |
| Runner groups | host group: each of `data-checks.yml` and `main-checks.yml` listed exactly at `main`; never reusable; each host job fails on an unexpected event. VM group: this repository, all workflows |
| VM pool enrollment | done |
| Apps | VM registrar and monitor App (engsys's); the overseer's App (section 3); promotion App (section 8) |
| Rulesets | section 3; `ppe` and `prod` as below; `promote-branches` moves its one bypass actor from the worker's App to the promotion App; creation, update and deletion of `v*` tags restricted (*in place*) |
| Code owners | `CODEOWNERS` names the maintainer for everything (*in place*) |
| Actions settings | fork approval for all external contributors, **confirmed before the guard lands**; an Active policy naming each file by exact path with exactly its events: `pull_request_target` for `data-checks.yml` and `promotion-source.yml`, and `pull_request_target` and `push` for `private-terms.yml`; no secrets or write tokens for forks |
| Secrets | release credentials in environments with required reviewers; others restricted by branch and workflow. `PRIVATE_TERMS` moves from a repository secret to an environment limited to `main`, without reviewers, so a branch's workflow can't read it |

**`private-terms` jobs.** A first job with no secret and no environment refuses a fork. The scan
job needs it and names the environment. The required check `private-terms` is a third job that
runs with `if: always()` and requires `success` from both, so a skipped scan fails it. That the
environment's `main` rule admits `pull_request_target` runs, for every base branch, is untested.

**Promotion.** A check that only the promotion App can post (`promotion-verified`, not the name of
the `promotion-source` job) verifies the head repository, the source commit on `main`, and that
commit's push evidence: the run, attempt and every expected job of `ci`, `Main checks gate` and
`private-terms`. For `prod` the commit is `main`'s tip. A `promote/ppe-*` commit has its own SHA,
so the App checks that its tree equals its source commit's and that the source is on `main`; `main` moving on doesn't make it stale. This narrows SPEC §7.8 and §7.9, which let any branch into `ppe` today; the SPEC change ships with the App. Only the App creates
`promote/*` branches, and it opens the promotion pull request and enables auto-merge, so the
maintainer is never its author. It re-checks when the target branch moves, and for `prod` when `main` moves, so a stale
candidate can't merge. `ppe` and `prod` require the check, dismiss stale approvals, require
approval of the last push, and block direct pushes, force pushes and deletion, with no bypass
actor (as today); the deployer verifies the evidence before it runs. That the maintainer's
approval still counts on a `prod` pull request whose head they pushed to `main` is untested.

**One pull request deploys.** A release to production is one pull request into `prod`. The
maintainer's approval is the only one: the pull request then merges by itself, the update to
`prod` starts the deploy runners on the servers, and they deploy. No environment approval
follows. `ppe` works the same way. Iterative work reaches the maintainer only when the overseer
or human proxy judges it risky; a deployment always does. To build: the pipeline behind this,
including automatic merge on approval and removal of the environments' required reviewers (their
branch restriction stays). Both are needed before a deploy runs without a second approval.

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
| `private-terms` gives a secret to a `pull_request_target` job, outside the lane | it must run before a same-repository pull request merges | the secret in an environment limited to `main` (section 6); never for a fork (it fails, "maintainer scan needed"); scanner from `main`; pull request read as Git objects; one fixed public line, not even a count. A manual scan can't satisfy the pull request's check, so for a fork the maintainer scans, then pushes a clean change to a branch here |
| `deploy` runs on a persistent runner from `ppe` and `prod` | interim deployment (SPEC §7.8) | its own runner, runner account and group per environment, apart from the data lane's, restricted to `deploy.yml` on that branch; the maintainer's approval of the promotion pull request |
| `ppe` is promoted from a `promote/ppe-*` branch, not `main` itself | the branch is built from a commit on `main` | the App check compares its tree with that commit's |
| `release` is hosted only | installers refuse other attestations (REQ-68a) | GitHub-hosted |
| `ppe` stays hosted until a VM canary passes | its one VM run lost its runner, cause unknown | single-use either way |
| Windows and macOS jobs are hosted | no such runners of ours yet | single-use. Real machines later need their own design |

## 8. Order of work

1. *Built in #510, not yet merged:* `test-linux` with the coverage step; mutation after it.
2. The fork refusal in `private-terms` (#512); then its environment and job split; later the
   maintainer's manual scan workflow.
3. The approval pilot (section 10). Settings (owner): fork approval confirmed, variables.
4. The guard; an exact hosted image, after the VM image has moved to the same release; step
   conditions on `runner.os`.
5. The data-only lane, its policy and hostile-input tests; a trial fork pull request; then the
   rulesets; then the owner adds the host inputs to the team rule, and, once section 6's
   conditions hold, the host runner.
6. Promotion App, taking over `promote/*` from the worker's builder; deployment branch rules,
   release evidence.
7. Mutation layout.
8. engsys's monitor: its App installed; alert only for a week, then act.

## 9. Where the guidance still doesn't fit

1. **How restricted paths are enforced.** The guidance lists them in `CODEOWNERS` with code
   owner review on `main`. Seriatim uses the ruleset's team rule, with the same effect.

A tag release (`release.yml`) keeps its environment approval: it publishes with a release
credential, and no pull request stands in for a tag push.

## 10. Approval pilot

### Rollout, in order

Only the maintainer changes teams, rulesets and App permissions. Labels marked † are not given
by GitHub's docs and are untested: check them on screen.

1. **Team and path rule.**
   1. `https://github.com/orgs/thurlow-research/teams` → **New team** → name
      `seriatim-maintainers` → **Create team**. On the team's page, **Members** → **Add a
      member**† → yourself.
   2. Repository → **Settings** → **Collaborators & teams** → **Add teams** → the team → role
      **Write**† → add.
   3. **Settings** → **Rulesets** → `main` → under *Require a pull request before merging*, the
      required-reviewers option† → **Reviewer:** the team; file patterns `.github/**` and
      `tools/ci/**`; 1 approval → **Save changes**.
2. **Dismissals.** Same ruleset and section → restrict who can dismiss pull request reviews† →
   add yourself and `seriatim-overseer` → **Save changes**. If the App can't be added, stop:
   the overseer couldn't release its holds.
3. **Test the native rules** (tests below).
4. **Remove the old gate.** Ruleset `main` → *Require status checks to pass* → remove
   `ci-change-gate` → **Save changes**. From here until step 5 the maintainer approves only after
   the overseer has, since nothing enforces that.
5. **The overseer status.**
   1. Its code, which lives with the overseer's tooling and not in this repository, is reviewed,
      installed and tested, and the overseer reviews every pull request into `main`.
   2. `https://github.com/organizations/thurlow-research/settings/apps/seriatim-overseer/permissions`
      → *Repository permissions* → **Commit statuses: Read and write** → **Save changes**.
   3. `https://github.com/organizations/thurlow-research/settings/installations` →
      `seriatim-overseer` → **Configure** → review and accept the new permission†.
   4. After the status has posted at least once (GitHub offers only sources seen in the last
      seven days): ruleset `main` → *Require status checks to pass* → add `overseer-approval` →
      expected source `seriatim-overseer`† → **Save changes**.
   5. Run the tests again.
6. **Later: narrow `CODEOWNERS`.** First give the `ppe` and `prod` ruleset the team as required
   reviewers for every file, and prove with a test promotion into each that touches no restricted
   path that it is blocked without the maintainer.

### Tests

Throwaway pull requests opened by the worker's App, titled `pilot test: …`, changing only a
comment, with auto-merge off. Nobody presses merge; read whether GitHub would allow it, then
close them.

| Throwaway pull request | Step 3 (native rules) | Step 5 (with the status) |
| --- | --- | --- |
| Changes a comment under `tools/ci/` | the team is requested; blocked until it approves | blocked until both approve |
| An ordinary change | the overseer's approval is enough | the same |
| Escalation: a comment under `deploy/` | held; blocked even with an approval; released after the maintainer approves | the same, and the status is green only then |
| A push after approval | approvals dismissed; blocked | and no status on the new head |
| Adds a workflow job named `overseer-approval` that passes | (not yet required) | still waiting for the App's status |
| Restricted path, approved only by the maintainer | **would merge**: the gap step 5 closes | must not merge |
| From a fork (needs a second account) | held | held |

The overseer must be told, before the tests, not to merge a `pilot test:` pull request, and not
to approve one titled `pilot test: unreviewed` (used for the maintainer-only case).

### Measures

Kept weekly for the pilot:

- **Asked:** pull requests where the team or a hold requested the maintainer.
- **Needed:** of those, the ones the maintainer marks `needed` when approving, meaning the change
  deserved a person.
- **Bypasses:** every merge by ruleset bypass, with its reason. The target is none.
