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
| `private-terms` | holds a secret (section 7) | `private-terms.yml` | PRT, push | code |
| `Main checks gate` | control | `main-checks.yml` | push to `main`, weekly, dispatch | hosted |
| `private-terms-maintainer` (section 7) | holds a secret | its own, manual | dispatch | hosted |
| `promotion-source` | control | `promotion-source.yml` | PRT into `ppe`, `prod` | hosted |
| `package-build`, `typecheck` | code | `ci.yml` | PR, push | code |
| `test-linux`: tests, then the *coverage step*, then the mutation plan step | code | `ci.yml` | PR, push | code |
| `test` (Windows, macOS) | code | `ci.yml` | PR, push | hosted |
| `ppe` | code | `ci.yml` | PR, push | hosted until a VM canary passes (section 7) |
| `test-quality-types` | code | `ci.yml` | PR | code |
| `mutation-shard` (several shards each) | code | `ci.yml` | PR, push | code |
| `mutation` (merge), `mutation-report`, `td-test-ids` | report reader, logic from `main` | `ci.yml` | PR, push | hosted |
| `ci` | control, the code lane's gate | `ci.yml` | PR, push | hosted |
| `checksums`, `record` (Linux) | code | `record-capacity.yml` | PR (paths), dispatch | code |
| `record` (Windows, macOS) | code | `record-capacity.yml` | PR (paths), dispatch | hosted |
| `plan`, `mirror` (`ppe-mirror`) | release | `ppe-mirror.yml` | push to `main`, restricted dispatch | hosted |
| `build`, `publish` | release | `release.yml` | protected `v*` tags | hosted |
| `deploy` | release | `deploy.yml` | push to `ppe`, `prod` | dedicated (section 7) |

The `security` and `secret-scan` workflows go away into `data-checks.yml` and `main-checks.yml`.
Jobs that run code stay on single-use runners on **every** event, `main` included (section 7).

*Built:* coverage is a named step of `test-linux`; `test` is Windows and macOS only; mutation
starts only after `test-linux` passes.

## 2. The data-only lane

Every job in `data-checks.yml` meets the rules the same way:

| Rule | How |
| --- | --- |
| 1. workflow from `main` | PRT, with a concurrency group per pull request that cancels superseded runs |
| 2. tools from `main` | `trusted/` checked out at the workflow's commit; packages only from `main`'s hash-pinned lock, no project installed; binaries checksum-pinned |
| 3. settings from `main` | passed explicitly, discovery off (table below) |
| 4. inert files | no checkout action: fetch the commit into a fresh repository with `GIT_CONFIG_NOSYSTEM=1` and `GIT_CONFIG_GLOBAL=/dev/null`; refuse modes 120000 and 160000 from `git ls-tree -r`; write regular files only, without filters, text conversion or LFS; check again for links |
| 5. no authority | `permissions: {}` for the workflow, `contents: read` per job; no secret, no environment |
| 6. runner state out of reach | fresh home and temp directory, no cache, bounded and redacted output. Keeping job processes from the runner's registration depends on engsys's host sandbox, to be confirmed |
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
| `pip-audit` | a lock parser on `main` that refuses path, Git, URL and editable sources and index options |
| `trivy` | `--config`, `--ignorefile` and `--secret-config` from `main` |

**New suppressions.** A data-only job lists every suppression a pull request adds (`noqa`,
`nosec`, type-check ignores, coverage and mutation pragmas, secret-scan allow comments). The
list is for the overseer, which judges each and escalates the risky ones. It doesn't fail the
pull request. Existing ones stay.

Before a job moves, a hostile-input test proves each of these: for example that no settings or
ignore file in the pull request is read, and no reference or link leaves it.

The code lane also checks that `uv.lock` matches the project, for each supported platform.

Because settings come from `main`, a pull request that changes one is judged by the old value
until it merges. These jobs read the pull request's head commit, not its test merge.

## 3. Gates and review

| Event | `Data-only gate` expects | `ci` expects |
| --- | --- | --- |
| PRT | every job of `data-checks.yml` | (not run) |
| PR | (not run) | `Route (code)`, `package-build`, `typecheck`, `test-linux`, `test`, `ppe`, `test-quality-types`, `mutation`, `td-test-ids`; `mutation-shard` when the plan has mutants |
| push to `main` | (not run) | the same without `test-quality-types` |

A gate fails on an expected job that failed, was cancelled or is missing. `mutation-report` never
gates. `private-terms` and `promotion-source` are required checks of their own. `Main checks gate` expects
every job of `main-checks.yml`; the promotion App verifies it for the commit `ppe` or `prod` takes.

Ruleset changes, all the owner's: add `Data-only gate`; remove `gitleaks`, `security` and `ppe`;
replace `ci-change-gate` with the team rule below, adding the rule first; restrict who can dismiss
reviews.
The new lane is tried with a real pull request from a fork before it is required; a dispatch
run doesn't prove it.

A gate's name can be imitated by another workflow, so gates stop mistakes; review stops attacks.

**Review.** `main` needs approval from someone with write access: the maintainer or the overseer
bot. The overseer escalates a risky change to the maintainer, so that human oversight scales.
Changes that weaken or remove a gate, change deployment or promotion, change repository settings
or rulesets, or cut a release are the maintainer's alone
([ruling A](https://github.com/thurlow-research/seriatim/issues/227#issuecomment-7646319943)).

**The maintainer as required reviewer.** Two kinds of change need the maintainer's approval:
one the overseer escalates, by adding the maintainer as a required reviewer, and one that touches
a restricted file (below). Either merges normally once the maintainer approves. **The ruleset
bypass is for emergencies only.**

Both use GitHub's own rules, so no check that a workflow could imitate stands for the
maintainer's approval:

- **Restricted files:** the `main` ruleset's *required reviewers* rule names a team holding the
  maintainer, for those file patterns. GitHub asks for the team and blocks until it approves.
- **Escalations:** GitHub has no per-pull-request required reviewer, and a requested review alone
  doesn't block. So the overseer posts a *request changes* review, a hold, and requests the
  maintainer. It blocks even if someone else approves. Once the maintainer approves the current
  head, the overseer dismisses its hold (*in place* in the overseer's tools). This rests on the
  overseer, and on only trusted identities being able to dismiss reviews.

Until the team rule exists, `ci-change-gate` still blocks CI changes and only a bypass gets past
it.

**Human attention is the scarcest resource.** The overseer and the human proxy arbitrate and
approve, and escalate to the maintainer only what is risky. No rule here sends a change to the
maintainer that the overseer can judge.

**Two controls, not one.** A path rule sends a narrow set of restricted files to the maintainer,
so that the gates aren't protected only by the reviewer they constrain. The overseer escalates
risky changes anywhere else. Restricted, and so needing the maintainer's approval:

| Restricted | Why |
| --- | --- |
| `.github/`, `tools/ci/` | workflows, gates, and the code that computes coverage and mutation results (covered today) |
| `deploy/` | promotion and deployment |
| `ppe/`, `tools/ppe_stage_node.py`, `tools/record_capacity.*` | code a gate runs |
| the tools' settings and ignore files, including `.gitleaks.toml`, `.security-ignore.toml`, `tests/conftest.py` | what the gates read |
| the lockfile of the data-only lane's tools | installed on a persistent runner |

To keep routine changes away from the maintainer, the gate settings move out of `pyproject.toml`
into files of their own, and the data-only lane's tools get a lockfile of their own, so that an
ordinary dependency update doesn't need a person. Until both are done, `pyproject.toml` and
`uv.lock` are not restricted and the overseer reviews them. Thresholds live in restricted files,
so lowering one needs the maintainer's approval; no separate threshold check is needed.

**The overseer as approver.** Its identity is separate from the author's. Its approval counts on
`main` and never on `ppe` or `prod`, which require the code owner. No review, or an incomplete
one, means no approval. Its review is the record. It escalates with a hold.

`CODEOWNERS` stays `*`. It is what requires the maintainer on every promotion into `ppe` and
`prod`, whatever files changed, so it is never narrowed to express the restricted list. The
team rule does that instead. A test promotion that touches no restricted file proves the release
rule still holds.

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
| Apps | VM registrar and monitor App (engsys's); promotion App (section 8) |
| Rulesets | section 3; `ppe` and `prod` as below; creation of `v*` tags restricted (*in place*) |
| Code owners | `CODEOWNERS` names the maintainer for everything (*in place*) |
| Actions settings | fork approval for all external contributors, **confirmed before the guard lands**; an Active policy allowing only `pull_request_target` for `data-checks.yml`, `private-terms.yml` and `promotion-source.yml`, each by exact path; no secrets or write tokens for forks |
| Secrets | release credentials in environments with required reviewers; others restricted by branch and workflow; `PRIVATE_TERMS` is a recorded exception (section 7) |

**Promotion.** A check that only the promotion App can post verifies the head repository, that
the commit is `main`'s tip, and that commit's push run, attempt and every expected job. `ppe` and
`prod` require it and block direct pushes, force pushes and deletion; only an administrator may
bypass it, in an emergency, and the deployer verifies the evidence before it runs.

**One pull request deploys.** A release to production is one pull request into `prod`. The
maintainer's approval is the only one: the pull request then merges by itself, the update to
`prod` starts the deploy runners on the servers, and they deploy. No environment approval
follows. `ppe` works the same way. Iterative work reaches the maintainer only when the overseer
or human proxy judges it risky; a deployment always does. To build: the pipeline behind this,
including automatic merge on approval and removal of the environments' required reviewers (their
branch restriction stays). Both are needed before a deploy runs without a second approval.

**Release.** The release build verifies the tagged commit's CI evidence; publishing is behind an
environment with required reviewers (*in place*); `ppe-mirror` dispatch is restricted.

The host runner stays stopped until the group restriction and the lane are in place.

## 7. Exceptions

| Exception | Reason | Replacement control |
| --- | --- | --- |
| Restricted paths use a team's required review, not `CODEOWNERS` and code owner review on `main` | `CODEOWNERS` stays `*` for promotions | the team rule; the overseer's holds |
| `private-terms` gives a repository secret to a `pull_request_target` job, outside the lane | it must run before a same-repository pull request merges | never for a fork (it fails, "maintainer scan needed"); scanner from `main`; pull request read as Git objects; one fixed public line, not even a count. Until the manual workflow exists, the maintainer scans locally and pushes a clean change to a branch here |
| `deploy` runs on a persistent runner from `ppe` and `prod` | interim deployment (SPEC §7.8) | its own runner, runner account and group per environment, apart from the data lane's, restricted to `deploy.yml` on that branch; the maintainer's approval of the promotion pull request |
| `ppe` is promoted from a `promote/ppe-*` branch, not `main` itself | the branch is built from `main`'s tree (SPEC §7.9) | the App check compares it with `main` |
| `release` is hosted only | installers refuse other attestations (REQ-68a) | GitHub-hosted |
| `ppe` stays hosted until a VM canary passes | its one VM run lost its runner, cause unknown | single-use either way |
| Windows and macOS jobs are hosted | no such runners of ours yet | single-use. Real machines later need their own design |

## 8. Order of work

1. *Built:* `test-linux` with the coverage step; mutation after it.
2. The fork refusal in `private-terms` (#512); later the maintainer's manual scan workflow.
3. Settings (owner): the team and its rule, restricted dismissals, then remove `ci-change-gate`; fork
   approval confirmed, variables.
4. The guard; an exact hosted image, after the VM image has moved to the same release; step
   conditions on `runner.os`.
5. The data-only lane, its policy and hostile-input tests; a trial fork pull request; then the
   rulesets, and the host runner.
6. Promotion App, deployment branch rules, release evidence.
7. Mutation layout.
8. engsys's monitor: its App installed; alert only for a week, then act.

## 9. Where the guidance still doesn't fit

1. **How restricted paths are enforced.** The guidance lists them in `CODEOWNERS` with code
   owner review on `main`. Seriatim uses the ruleset's team rule, with the same effect.

A tag release (`release.yml`) keeps its environment approval: it publishes with a release
credential, and no pull request stands in for a tag push.
