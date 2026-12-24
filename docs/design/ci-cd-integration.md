# How Seriatim follows the engsys CI/CD guidance

Status: **proposed**, for review beside engsys's guidance (`docs/ci-cd.md`, engsys PR #39, at
commit `332b2a5`). What runs today is in [CI-CD.md](../CI-CD.md). Unless marked *built*, nothing
here exists yet. Section 9 lists where the guidance doesn't fit Seriatim; read it first.

Seriatim is a **public** repository in an organization. So unreviewed code runs only on
single-use runners, reviewed code doesn't run on a persistent runner either, and fallback
applies. No pool size is assumed anywhere in the workflows.

## 1. Every job

**Runner names:** *code* is the guard's `code-runner` (VM pool; GitHub-hosted in a fallback).
*Data* is `data-runner` (host pool; GitHub-hosted in a fallback). *Hosted* is always
GitHub-hosted. New workflow files of the data-only lane are named `data-*.yml`.

| Job | Lane | Workflow | Events | Runner |
| --- | --- | --- | --- | --- |
| `Deployed configuration` (guard) | control | every workflow with lane jobs | that workflow's | hosted |
| `lint` (ruff check and format) | data-only | `data-checks.yml` | `pull_request_target`, `push` | data |
| `contract-lint` | data-only | `data-checks.yml` | same | data |
| `ip-literals` | data-only | `data-checks.yml` | same | data |
| `pr-size` | data-only | `data-checks.yml` | `pull_request_target` | data |
| `test-quality` (static screen) | data-only | `data-checks.yml` | `pull_request_target` | data |
| `gitleaks` | data-only | `data-checks.yml` | `pull_request_target`, `push`, weekly | data |
| `ignore-lint` | data-only | `data-checks.yml` | same | data |
| `bandit` | data-only | `data-checks.yml` | same | data |
| `pip-audit` (Linux) | data-only | `data-checks.yml` | same | data |
| `pip-audit` (Windows, macOS) | data-only | `data-checks.yml` | same | hosted |
| `trivy` | data-only | `data-checks.yml` | same | data |
| `Data-only gate` | control | `data-checks.yml` | same | hosted |
| `private-terms` | control, holds a secret (section 7) | `private-terms.yml` | `pull_request_target`, `push` | hosted |
| `ci-change-gate` | control: reads the file list through the API | `ci-change-gate.yml` | `pull_request_target` into `main` | hosted |
| `promotion-source` | control: reads the pull request through the API | `promotion-source.yml` | `pull_request_target` into `ppe`, `prod` | hosted |
| `package-build` (from `lint`) | code | `ci.yml` | `pull_request`, `push` | code |
| `typecheck` | code: mypy plugins | `ci.yml` | same | code |
| `test-linux`: tests, *coverage step*, mutation plan step | code | `ci.yml` | same | code |
| `test` (Windows, macOS) | code | `ci.yml` | same | hosted |
| `ppe` | code | `ci.yml` | same | code (section 7) |
| `test-quality-types` | code | `ci.yml` | `pull_request` | code |
| `mutation-shard` (several shards each) | code | `ci.yml` | `pull_request`, `push` | code |
| `mutation` (merge) | report reader | `ci.yml` | same | hosted |
| `mutation-report` | report reader | `ci.yml` | same | hosted |
| `td-test-ids` | report reader | `ci.yml` | same | hosted |
| `ci` (code-lane gate) | control | `ci.yml` | same | hosted |
| `record` (Linux) | code | `record-capacity.yml` | `pull_request` (paths), dispatch | code |
| `record` (Windows, macOS) | code | `record-capacity.yml` | same | hosted |
| `checksums` | code: its steps are in a `pull_request` workflow | `record-capacity.yml` | same | code |
| `plan`, `mirror` (`ppe-mirror`) | release: package write | `ppe-mirror.yml` | `push` to `main`, dispatch | hosted |
| `build`, `publish` (release) | release | `release.yml` | tags `v*` | hosted |
| `deploy` | release | `deploy.yml` | `push` to `ppe`, `prod` | dedicated (section 7) |

The `security` and `secret-scan` workflows go away: their jobs move into `data-checks.yml`,
including the weekly schedule. The weekly scans are data-only jobs, so they run on `data-runner`
and never deploy.

*Built:* coverage is a named step of `test-linux`, after the tests; `test` is Windows and macOS
only; mutation starts only after `test-linux` passes.

## 2. The data-only jobs and the seven rules

Rules 1, 4, 5, 6 and 7 are met the same way by every job in `data-checks.yml`:

- **1, workflow from `main`:** `pull_request_target`.
- **4, inert files:** a first step lists the pull request's tree with `git ls-tree -r` and fails
  on mode 120000 (symlink) or 160000 (submodule). Only then are files checked out, with LFS and
  filters off, into a directory apart from `main`'s.
- **5, no authority:** `permissions: contents: read`, no secrets, `persist-credentials: false`.
- **6, required:** `Data-only gate` needs every job of the workflow.
- **7, policy:** section 6.

Rules 2 (tools) and 3 (settings) per job. "Main" is a separate checkout of `main`; tools are the
versions its lock or workflow pins; nothing runs from inside the pull request's tree.

| Job | Tool | Settings, and how the pull request's are ignored |
| --- | --- | --- |
| `lint` | ruff from main's lock | `--config` main's `pyproject.toml`, `--no-cache`; no discovery in the tree |
| `contract-lint` | main's `contract_lint.py`, validator from main's lock | no settings; non-local `$ref`s refused **before** validation |
| `ip-literals` | main's `ip_literals.py` | allowlist in main's script |
| `pr-size` | main's `pr_size.py`, over Git objects | limits in main's script |
| `test-quality` | main's `test_quality.py`, over Git objects | baseline from main |
| `gitleaks` | checksum-pinned binary | `--config` main's `.gitleaks.toml`; ignore file from main |
| `ignore-lint` | main's `security_ignore.py` | reads the tree's `.security-ignore.toml` as data, to validate it |
| `bandit` | bandit from main's lock | `-c` and `--ini` from main; ignores from main's `.security-ignore.toml` |
| `pip-audit` | pip-audit from main's lock | requirements from the tree's `uv.lock`, read by a parser on main (section 9) |
| `trivy` | checksum-pinned binary | `--config` and `--ignorefile` from main; empty files if main has none |

Each tool's flag for ignoring the tree's own settings is to be **proven by a test** with a
hostile configuration file before its job moves: for example that gitleaks then reads no
`.gitleaksignore` and bandit no `.bandit` from the tree.

Two changes in behaviour follow from rule 3: a pull request that adds a security exception or
changes a lint setting is judged by `main`'s until it merges (SPEC REQ-63 changes); and these
jobs read the pull request's head commit, not its test merge.

## 3. Gates

| Gate | Fails when | Required on |
| --- | --- | --- |
| `Data-only gate` | a lane job failed, was skipped or cancelled, or is missing. `pr-size` and `test-quality` are expected skips on `push` | `main` |
| `ci` | a guard, code-lane or report-reader job failed, was skipped or cancelled, or is missing; `ppe` is one of them | `main` |
| `private-terms` | the scan finds a term or can't run | `main` |
| `ci-change-gate` | the pull request changes `.github/` or `tools/ci/` | `main` |
| `promotion-source` | the promotion's source is wrong | `ppe`, `prod` |

`ci-change-gate` and `private-terms` stay **outside** `Data-only gate` (section 9).

Ruleset changes, all the owner's: add `Data-only gate`; remove `gitleaks`, `security` and `ppe`.

**Review is deliberately not code owner review.** `main` needs approval from someone with write
access: the maintainer or the overseer bot. The overseer escalates a risky change by adding the
maintainer as a required reviewer, so that human oversight scales. A change that weakens or
removes a gate, changes deployment or promotion, changes repository settings or rulesets, or
cuts a release is the maintainer's alone to approve and merge
([ruling A](https://github.com/thurlow-research/seriatim/issues/227#issuecomment-7646319943)).
Changes to CI/CD are to be mergeable only by a ruleset bypass that the human code owner alone
holds (being put in place). That bypass, with `ci-change-gate`, is what protects `ci`.

Every other CI gate is green before the code owner looks at the change, so the only red check
left is `ci-change-gate`. The code owner uses the bypass only when both of these hold, and
exercises judgement each time:

- **The overseer's review has passed.** That is its approval, or, for a change that is the
  maintainer's alone to approve, its recommendation that the change is ready.
- **The code owner approves it themselves.**

GitHub doesn't enforce that pairing; it is the maintainer's rule. A bypass skips every rule of its ruleset, so they check the other results
before using it. (Giving `ci-change-gate` a ruleset of its own would narrow what a bypass can
skip; that is an option, not part of this design.)

## 4. Mutation

*Deployment settings, not design:* the values suit today's host and GitHub's runners.

| Variable | Initial value | Why |
| --- | --- | --- |
| `ENGSYS_MUTATION_SHARDS_PER_JOB` | 4 | the VM's vCPUs |
| `ENGSYS_HOSTED_MUTATION_SHARDS_PER_JOB` | 4 | GitHub's Linux runner for public repositories |
| `ENGSYS_MUTATION_MAX_JOBS` | 2 | keeps today's limit of 8 shards |
| `ENGSYS_MUTATION_MIN_MUTANTS_PER_SHARD` | 150 | today's shard size |

Changes to Seriatim: `tools/ci/mutation.py` takes these instead of its constants; the plan
becomes a named step of `test-linux`, so `mutation-plan` goes; each shard in a job gets its own
workspace and `MUTATION_MAX_CHILDREN=1`; the merge job checks every shard against the plan, as
now. A shard then has a quarter of the cores it has today, so REQ-61's 60-minute limit must be
measured again.

## 5. Fallback

The monitor runs on the monitoring host and follows the guidance's pool-down conditions and
default thresholds. It lives with that host's configuration, not here.

- **Signal:** it sets `ENGSYS_FALLBACK=true` and deletes it after `RECOVER_SEC` healthy. It
  writes nothing else.
- **Waiting runs:** at failover it finds this repository's runs with a job queued for a
  self-hosted runner, cancels each, waits until it has completed, and re-runs **all** its jobs,
  so the guard runs again. It re-runs only a run whose commit is still the pull request's head
  or is on `main` (an old commit's re-run would cancel the newer one), and records what it
  cancelled so a later pass can finish. A job already running finishes where it is.
- **App:** used for nothing else, installed for this repository; key on the monitoring host,
  readable only by the monitor's account.

| Permission | Level |
| --- | --- |
| Repository variables | read and write |
| Repository actions | read and write |
| Organization self-hosted runners | read |

If the monitoring host is down nothing fails over. The owner accepts that.

## 6. Repository setup

| Item | Seriatim |
| --- | --- |
| Actions variables | `ENGSYS_RUNNER_LABEL` and `ENGSYS_GITHUB_RUNNER_GROUP` (set); `ENGSYS_VM_RUNNER_GROUP` (set); `ENGSYS_VM_LABEL` (**unset today**, must be set before the guard lands); `ENGSYS_HOSTED_LABEL=ubuntu-26.04`; the four mutation variables. Retire `ENGSYS_MUTATION_SHARDS_PER_RUNNER`, `ENGSYS_RUNNER_OPERATORS`, `RUNNER_PROBE_CLIENT_ID` and `runner_route.py` (#490) |
| Runner groups | VM group: this repository, public allowed, all workflows. Host group: this repository, restricted to `data-*.yml` at `refs/heads/main` |
| VM pool enrollment | `thurlow-research/seriatim`, by the host operator (done) |
| Apps | VM registrar (engsys's); monitor App (new); promotion and deployment Apps: none yet (section 7) |
| Rulesets | section 3 |
| Code owners | `CODEOWNERS` names the maintainer for everything; code owner review stays off (section 7) |
| Actions settings | fork approval for all external contributors (to confirm); an Active Actions policy for `data-*.yml` allowing `pull_request_target`, `push`, `schedule`, `workflow_dispatch`, plus entries letting `private-terms.yml`, `ci-change-gate.yml` and `promotion-source.yml` use `pull_request_target`; no secrets or write tokens for forks |
| Secrets | move `PRIVATE_TERMS` to an environment limited to `main` |

The host runner is stopped today and is started again only when the group restriction and the
data-only lane are in place.

## 7. Exceptions

| Exception | Reason | Replacement control |
| --- | --- | --- |
| No required code owner review | to scale human oversight (section 3) | approval by a writer; the overseer escalates risky changes; CI/CD changes merge only by the human code owner's bypass, after the overseer's review has passed and their own approval (section 3) |
| `deploy` runs on a persistent runner from `ppe` and `prod` | interim deployment (SPEC §7.8) | its own runner and group per environment, restricted to `deploy.yml` on that branch; environment approval; `promotion-source` |
| No promotion App: `promotion-source` is a GitHub Actions check | not built | required, bound to GitHub Actions, run from `main`; approval as above |
| `private-terms` is outside the data-only lane | it needs a secret, which rule 5 forbids | hosted runner; scanner from `main`; reads Git objects only; its own required check |
| `release` is hosted only, fallback or not | installers refuse other attestations (REQ-68a) | GitHub-hosted |
| `ppe` stays hosted until a run has passed on a VM | its one VM run lost its runner, cause unknown | single-use either way |
| Windows and macOS jobs are hosted | no such runners of ours | single-use. Later, real machines, which need their own design |

## 8. Changes from today, in order

1. *Built:* `test-linux` with the coverage step; mutation after it.
2. Settings (owner): variables, VM group, fork approval, the bypass rule for CI/CD changes.
3. The guard, used by the code lane; pin `ubuntu-26.04`; step conditions use `runner.os`. The VM
   image moves to 26.04 first, so both kinds of runner match.
4. The data-only lane: policy, workflows and hostile-input tests. They take effect only once on
   `main`, so they are proven by dispatch before anything depends on them.
5. Ruleset changes, then remove `security`, `secret-scan` and the old jobs; restrict and start
   the host runner.
6. Mutation layout.
7. The monitor: alert only for a week, then act.

Each step that touches `.github/` or `tools/ci/` needs the maintainer's merge bypass, with
updates to SPEC §7.9 and §8.4, ADR-001 T17 and `tests/tools/test_ci_runners.py`.

## 9. Where the guidance doesn't fit

For the reviewers. None of these is worked around above without being named.

1. **Reviewed code on a persistent runner.** "The rule" allows it only in a private repository.
   But the data-only lane runs `main`'s own scripts (`contract_lint.py`, `pr_size.py` and
   others) on the host pool of a public one. We read rule 2 as allowing that. Please say so, or
   these jobs move to single-use runners.
2. **The secret in `private-terms`.** A required data-reading check that needs a secret fits no
   lane: rule 5 excludes it, and it isn't a release.
3. **`ci-change-gate` inside one gate.** It fails on purpose for CI changes, and the maintainer
   bypasses it. Inside `Data-only gate`, the same red check would also stand for a failed secret
   scan or lint, so it stays a check of its own.
4. **PR-only jobs and "fails on any skipped job".** On `push` there is no pull request for
   `pr-size` or `test-quality`; the gate has to expect those skips.
5. **The manual switch.** Today, unsetting `ENGSYS_VM_LABEL` sends CI to GitHub. A guard that
   fails closed on a missing setting turns that into a broken run. And `ENGSYS_FALLBACK` set by
   hand would be deleted by the monitor on recovery. The maintainer needs a switch the monitor
   never touches: we propose that an unset label means "hosted", not an error.
6. **Recovery without work.** Once failed over, the VM pool gets no jobs, so it looks healthy
   even if it can't boot, and CI would flap. We propose a canary run before deleting the
   variable.
7. **`pip-audit` without `uv`.** Exporting requirements runs `uv` against the pull request's
   files. We propose a parser of `uv.lock` on `main`; a shared one in engsys would be better.
8. **The guard's code.** Is it engsys's to ship, or each repository's to write? It must come
   from `main` either way.
9. **Code owner review.** The guidance requires it and rests the code lane's gate on it.
   Seriatim uses write-access approval with escalation, and a human-only bypass for CI/CD.
10. **What counts as CI/CD.** `ci-change-gate` covers `.github/` and `tools/ci/`. CI also runs or
    obeys files elsewhere: `ppe/`, `tools/ppe_stage_node.py`, `tools/record_capacity.*`,
    `.gitleaks.toml`, `.security-ignore.toml` and the tool settings in `pyproject.toml`. A
    change to these needs no bypass today. The rule being put in place should say which count.
