# Seriatim CI/CD

This describes what the workflows on `main` do. The rules they enforce are in
[SPEC](SPEC.md) §7 and §8; where the two disagree, the SPEC is the requirement and this page is
wrong. Proposed changes are in the
[CI/CD design](design/ci-cd-integration.md).

## Flow

```
pull request ──> ci, security, secret-scan, private-terms ──> merge to main
main ──> ci, security, secret-scan, private-terms again
tag vX.Y.Z[-rc.N] ──> release: build ──> maintainer approval ──> publish
branch ──> promotion pull request ──> ppe           (to test a branch before it merges)
main ──> promotion pull request ──> ppe             (maintainer approval, then deploy)
  ──> smoke test on ppe of that exact main commit
  ──> pull request main ──> prod                    (maintainer approval, then deploy)
```

Deployment is interim (SPEC §7.8). Each promotion pull request needs the maintainer's approval,
and so does each `deploy` job, through its environment. A promotion comes from a branch of this
repository, never a fork. `promotion-source` checks the source only, **not** the smoke test: before
approving `prod`, the maintainer checks that the same `main` commit passed it, and if `main` has
moved, deploys to `ppe` and tests again (REQ-70).

## Workflows

| Workflow | Runs on | Jobs | Required check |
| --- | --- | --- | --- |
| `ci` | pull requests, pushes to `main` | build, test, mutation and static checks (below) | `ci`, and `ppe` |
| `security` | pull requests, pushes to `main`, Mondays | `ignore-lint`, `bandit`, `pip-audit` (three systems), `trivy` | `security` |
| `secret-scan` | every push, pull requests, Mondays | `gitleaks`, full history | `gitleaks` |
| `private-terms` | pull requests (from `main`'s copy), pushes to `main` | scans for private terms; holds a secret. A pull request from another repository is not scanned: it fails first with `maintainer scan needed`, and waits for [fork intake](design/ci-cd-integration.md), which is not built yet | `private-terms` |
| `PR file checks` | pull requests into `main` (from `main`'s copy) | `Threshold changes`, below | not yet |
| `promotion-source` | pull requests into `ppe` or `prod` | checks where a promotion came from | on `ppe` and `prod` |
| `record-capacity` | pull requests that touch the recording scripts, the node package, lock, manifests or this workflow; manual | runs the scripts on three systems | no |
| `ppe-mirror` | pushes to `main` that change `ppe/upstream/compose.yaml`, `tools/ci/ppe_mirror.py` or this workflow; manual, dispatched from `main` | copies images to GHCR | no |
| `release` | tags `v*` | `build`, `publish` | no |
| `deploy` | pushes to `ppe` or `prod` | `deploy`, on that environment's runner | no |

A pull request that changes `.github/`, `tools/ci/` or `ci/gates.toml` needs an approval from the
`seriatim-maintainers` team. The
[`main` ruleset](https://github.com/thurlow-research/seriatim/rules/27341402) requires it
(SPEC §7.9). The ruleset does not check the order of reviews, so the maintainer approves such a
pull request only after the overseer has reviewed its latest commit.

### Thresholds

The minimum coverage and mutation score are in [`ci/gates.toml`](../ci/gates.toml). `Threshold
changes` fails a pull request that lowers or removes one until a login listed in the repository
variable `ENGSYS_THRESHOLD_APPROVERS` approves its current head; then re-run the job. It is not a
required check yet, so it shows red without blocking a merge.

### The `ci` jobs

| Job | What it does | Runs the product or its tests? |
| --- | --- | --- |
| `lint` | ruff, format check, hash-pinned package build | no |
| `typecheck` | `mypy --strict` | no |
| `test-linux` | the unit and component suites on Linux, then combined and branch coverage at or above the [threshold](#thresholds) | yes |
| `test` | the same suites on Windows and macOS; on Windows also the deploy scripts' Pester tests, on Windows PowerShell 5.1; on macOS also the deploy scripts' bats tests, on the system bash 3.2 | yes |
| `ppe` | behaviour tests against real micro-models in Docker Compose, then, on a pull request, three runs of each changed behaviour test | yes |
| `td-test-ids` | checks the test reports against the test IDs in the designs | no |
| `mutation-plan` | lists the mutants in scope and splits them into at most 8 shards | no |
| `mutation-shard` | runs the tests against each shard's mutants | yes |
| `mutation` | merges the shard counts; fails below the [threshold](#thresholds) | no |
| `mutation-report` | lists surviving mutants; never fails the run | no |
| `contract-lint` | validates the API contract | no |
| `ip-literals` | refuses disallowed IP addresses | no |
| `pr-size` | at most 15 files and 150,000 bytes (lock files excluded) | no |
| `test-quality` | static screen of changed tests | no |
| `test-quality-types` | type check, and three runs of each changed test outside `tests/behaviour/` | yes |
| `ci` | fails unless every job it needs passed; on a push to `main`, `pr-size`, `test-quality` and `test-quality-types` may be skipped | no |

"No" still means the job may run a script from `tools/ci/`, which a pull request can change.
The team rule on `.github/` and `tools/ci/` is what stops such a change from reaching `main`
unreviewed.

`test-linux` runs the suite once and then checks coverage in a step of its own, so a low number
shows as that step failing, not as a test.

### Order

In `ci` and `security`, only these jobs wait for others; every other job in them can run at the
same time:

- `td-test-ids` after `test-linux`, `test` and `ppe`
- `mutation-plan` after `test-linux`, then `mutation-shard`, `mutation` and `mutation-report`
- `ci` and `security` after the jobs they roll up

Mutation waits for the Linux tests and coverage because its shards are the costliest jobs and
the pool is small. It doesn't wait for Windows, macOS or the PPE.

A newer push to a pull request cancels its `ci` run. Runs on `main` are never cancelled.

## Where Linux jobs run

Linux jobs choose their runner from the repository Actions variable `ENGSYS_VM_LABEL`:

- **set:** a single-use VM in the organization runner group `engsys-vm`, one job per VM;
- **unset:** a GitHub-hosted `ubuntu-26.04`.

A pull request from another repository, or with a missing head repository (a pull request event
with no pull request in its payload included), runs every job on
GitHub-hosted runners, whatever the variable says. A fork's edited workflow can still name the
pool, so check a fork's workflow and CI paths before you approve its run. A member's fork runs
without that approval.

`ppe`, `release` and `deploy` don't use the variable. Windows and macOS jobs always run on
GitHub-hosted runners.

**The variable is a manual switch. Nothing fails over by itself.** If the pool is down while the
variable is set, jobs stay queued, and GitHub fails them after 24 hours.

The pool runs at most 2 VMs at once (4 vCPUs, 8 GB memory, 40 GB disk) and the host's capacity may be
shared with other work. Its image is minimal, so jobs install what else they need. A VM has outbound
HTTP and HTTPS to public addresses and DNS only, and lives at most 360 minutes.

### Switching by hand

```
gh variable delete ENGSYS_VM_LABEL                  # to GitHub-hosted
gh variable set ENGSYS_VM_LABEL --body engsys-vm    # back to the VMs
```

A job keeps the runner it was queued for. After switching, cancel any run still waiting for a
VM, wait until it has finished cancelling, then re-run it. The new attempt reads the variable
again.

## Releases and deployment

- **Release** (SPEC §7.6): a `vX.Y.Z` or `vX.Y.Z-rc.N` tag on a commit of `main` builds the
  packages, then waits for the maintainer's approval in the `release` environment before
  attesting and publishing (an rc as a pre-release). It runs only on GitHub-hosted runners,
  because installers refuse an attestation from a self-hosted one (REQ-68a).
- **Interim deployment** (SPEC §7.8): `ppe` and `prod` change only through approved pull
  requests. `deploy` runs on that environment's own self-hosted runner. A `ppe` deployment first
  removes the PPE project's containers, networks and volumes. Nothing is deployed yet.

## Dependencies

Dependabot opens weekly grouped pull requests for Python packages, GitHub Actions and the PPE's
image digests. They are never merged automatically.
