# CI runner placement and failover

Status: **planned**. Except where it says otherwise, nothing here is built. The current
behaviour is in [CI-CD.md](../CI-CD.md). It follows engsys's CI/CD contract (engsys
`docs/ci-cd.md`, in review); the points still open are at the end.

## Goals

1. Run Linux jobs on our own runners, and nothing a pull request can change on a persistent one.
2. Move CI to GitHub-hosted runners by itself when ours can't take jobs, and back again.
3. Never override a maintainer who switched our runners off.

## 1. Routing

A pull request controls its own workflow files. A pull request job on a persistent runner could
therefore run anything its author writes, even if the job on `main` only reads files. So jobs in
a pull request's own workflows run on single-use runners only. A job that only reads the pull
request's files may use the host runner if it comes from `main` (the data-only lane, below).

The first matching row wins.

| # | Job | Runner |
| --- | --- | --- |
| 1 | `release` | GitHub-hosted: installers refuse other attestations (SPEC REQ-68a) |
| 2 | `deploy` | the environment's own runner (SPEC §7.8) |
| 3 | Windows and macOS legs | GitHub-hosted, until we have our own |
| 4 | Linux job while the fallback variable is set, or the VM label is unset | GitHub-hosted |
| 5 | the data-only lane (`pull_request_target`, from `main`) | host runner |
| 6 | `pull_request`: a job that only reads the run's own reports | GitHub-hosted |
| 7 | any other `pull_request` job | VM |
| 8 | weekly scheduled scans | VM; they never deploy |
| 9 | a default-branch job listed for the host runner | host runner |
| 10 | anything else | VM |

A guard job, on a GitHub-hosted runner, is the single place routing happens. It reads the
variables and gives every other job its `runs-on`. It doesn't look for idle runners, since VMs
exist only once jobs queue. A fallback changes no job or check name, so rulesets don't change
with it.

### The host runner

It runs default-branch workflows only. Its runner group admits only the reviewed workflow files
as they are on `main`, so a pull request can't route itself there. That restriction, not the
guard, is what keeps it safe. It is currently stopped.

### The data-only lane

A job that only reads a pull request's files is safe on the host runner only if the pull request
can't change the job. So these run in `pull_request_target` workflows, loaded from `main`:
`lint` and format, `gitleaks`, `bandit`, the dependency audit, `trivy`, `contract-lint`,
`ip-literals`, `pr-size`, `test-quality`, `private-terms` and `ci-change-gate`.

Every lane workflow follows these rules:

- `permissions: contents: read`, and no secrets except the one `private-terms` needs.
- Before anything else, list the pull request's tree from git objects (`git ls-tree -r`) and
  refuse it if it holds a symlink (mode 120000) or a submodule (160000). A scanner that follows
  a link could print a host file, such as the runner's credentials, into a public log.
- Check out with LFS off.
- Call each tool directly, at the version `main`'s lock pins, with `main`'s configuration and
  ignore files passed explicitly (for ruff, `--isolated` or `--config`). A configuration file in
  the pull request must never be picked up.
- Run nothing from the pull request's tree, `uv` included: `uv run` builds the project. Scripts
  come from `main`'s checkout, in a directory apart from the pull request's files.

So a pull request that changes a tool's configuration or an ignore entry is judged by `main`'s,
and the change takes effect once merged.

One always-run job, `Data-only gate`, fails unless every lane job passed. The ruleset requires
it (a maintainer change). The pull request can't edit its job list, so it is stronger than `ci`.

**Actions policy.** GitHub restricts `pull_request_target` on public repositories unless an
Actions policy allows it, and keeps a policy an organization already had. The policy lists every
lane workflow by path, or by a pattern such as `.github/workflows/data-*.yml`, for
`pull_request_target` only.

The remaining risk is a parser bug in one of the tools, triggered by a hostile file. The host
runner has no root, a restricted network and its own user.

### Jobs that stay in the pull request's workflow

`ci`, the `mutation` merge, `mutation-report` and `td-test-ids` read reports the pull request's
own run produced. They run on GitHub-hosted runners, which are single-use. They gate merging
only. `typecheck` runs on a VM, because mypy's configuration can load plugins. `lint`'s package
build runs code, so it moves to a VM job.

### Static checks and coverage

Each static check stays its own job, so a failure names its cause. The suite runs once on Linux
(`test-linux`), and a named step after the tests checks coverage (built).

### Every job runs on both kinds of runner

The same pinned tool versions, no host-only paths, and no reliance on a runner's local cache.
Step conditions test `runner.os`, never a matrix label.

### Windows and macOS, later

A job will send this work to real Windows and macOS machines. Those aren't single-use, so
running a pull request's code on one needs its own design first.

## 2. Mutation layout

Mutation starts only after `test-linux` passes, coverage included (built). The rest is planned.

Keep: shards of about 150 mutants, never one job per mutant; changed functions only on pull
requests; and the `mutation` merge job, which always runs when there is a plan and checks every
shard against it.

Change: run several shards per job.

- **Shards per job** is the runner's vCPU count, read from an Actions variable for the current
  runner target.
- **Jobs** grow with the change, up to a configured maximum. A small change uses one job; a
  large one spreads shards over several jobs, each on its own runner.
- **Total shards** is jobs times shards per job. At the maximum, shards get larger.

The layout is the same on GitHub-hosted runners during a fallback. It must be correct when the
jobs run one after another, because VM capacity is shared. No workflow hard-codes a shard or
worker count. Each shard in a shared job gets its share of the cores and its own workspace, so
the job's time limit (SPEC REQ-61) has to be measured and set again.

## 3. Gates a pull request can change

`ci`'s list of required jobs lives in the pull request's own workflow, as do its `runs-on`
values. The protection is maintainer review of any change under `.github/` or `tools/ci/`, which
`ci-change-gate` enforces from `main`. A later engsys release replaces this with a check that
only an App can post, after verifying the run.

## 4. Fallback

The repository is public, so speed comes before cost.

### Variables

| Variable | Written by | Meaning |
| --- | --- | --- |
| `ENGSYS_VM_LABEL` | the maintainer only | manual switch: unset means never use VMs |
| fallback variable (name to be agreed with engsys) | the monitor only | a self-hosted runner is down |

Each has one writer, so the monitor can't undo a manual switch-off.

### Monitor

A service on our monitoring host, apart from the machine it watches, run by a 1-minute timer.
It reads the telemetry that host already collects, and GitHub's API for this repository's runs.

| Signal | Down when | For |
| --- | --- | --- |
| VM controller's heartbeat | over 2 minutes old | 5 minutes |
| Queued VM jobs with no VM running | any | 5 minutes |
| Oldest queued VM job over 30 minutes old, and no VM started in that time | true | at once |
| Host runner's service | inactive | 5 minutes |

The thresholds are starting values. If the monitor can't read the telemetry it alerts and
changes nothing. It lives with the monitoring configuration, outside this repository, because it
names hosts. engsys's contract proposes a scheduled GitHub workflow instead; we chose the
monitoring host because it can read the pool's own telemetry, and GitHub can delay or drop
scheduled runs.

When a runner is down it:

1. sets the fallback variable, so every new run goes to GitHub-hosted runners;
2. cancels runs still waiting for a self-hosted runner and, once each has completed, re-runs all
   its jobs, so the guard reads the variable again;
3. alerts the maintainer.

It re-runs only a run whose commit is still the pull request's head, or is on `main`:
re-running an old commit would cancel the newer run. It records what it cancelled, so a later
pass finishes the job. A job already running finishes where it is.

It clears the variable after the runners have been healthy for a configured time. A repository
that has fallen back sends the VMs no work, so health is proven by a canary job that bypasses
the guard and targets the VMs.

### Credential

A GitHub App used for nothing else, installed only on this repository. Its private key stays on
the monitoring host, readable only by the monitor's service user, so no pull request can reach
it.

| Repository permission | Level | For |
| --- | --- | --- |
| Variables | read and write | the fallback variable |
| Actions | read and write | list, cancel, re-run and dispatch runs |
| Metadata | read | required by GitHub |

### Limits

- If the monitoring host is down, nothing fails over, and its own alerts are down with it.
- Jobs that start on a VM and then fail (lost runner, bad image) aren't detected. The
  maintainer unsets `ENGSYS_VM_LABEL`.

## 5. Rollout

1. Coverage checked in `test-linux`, and mutation after it (built).
2. Several shards per job, with counts from configuration.
3. The guard, the routing table, the data-only lane with its gate, its Actions policy and the
   required check, then the host runner again.
4. The monitor, its App and the canary; alert only for a week.
5. Set the VM label again, after confirming that **Require approval for all external
   contributors** is on for fork pull requests (SPEC §7.9).

Each step that changes `.github/` or `tools/ci/` needs the maintainer's merge bypass, with
updates to SPEC §7.9, ADR-001 T17 and `tests/tools/test_ci_runners.py`.

## Open points

- **Report readers on GitHub.** The maintainer wants every Linux job on our own runners; rows
  5 and 6 put `ci`, the mutation merge and `td-test-ids` on GitHub-hosted ones.
