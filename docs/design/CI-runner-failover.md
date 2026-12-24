# CI runner placement and failover

Status: **planned**. Except where it says otherwise, nothing here is built. The current
behaviour is in [CI-CD.md](../CI-CD.md). It follows engsys's CI/CD contract (engsys
`docs/ci-cd.md`, in review); the points still open are at the end.

## Goals

1. Run Linux jobs on our own runners, and no pull request's job on a persistent one.
2. Move CI to GitHub-hosted runners by itself when ours can't take jobs, and back again.
3. Never override a maintainer who switched our runners off.

## 1. Routing

A pull request controls its own workflow files. A pull request job on a persistent runner could
therefore run anything its author writes, even if the job on `main` only reads files. So pull
request jobs run on single-use runners only: a VM, or GitHub-hosted during a fallback.

The first matching row wins.

| # | Job | Runner |
| --- | --- | --- |
| 1 | `release` | GitHub-hosted: installers refuse other attestations (SPEC REQ-68a) |
| 2 | `deploy` | the environment's own runner (SPEC §7.8) |
| 3 | Windows and macOS legs | GitHub-hosted, until we have our own |
| 4 | Linux job while the fallback variable is set, or the VM label is unset | GitHub-hosted |
| 5 | any `pull_request` job | VM |
| 6 | weekly scheduled scans | VM; they never deploy |
| 7 | a default-branch job listed for the host runner | host runner |
| 8 | anything else | VM |

A guard job, on a GitHub-hosted runner, is the single place routing happens. It reads the
variables and gives every other job its `runs-on`. It doesn't look for idle runners, since VMs
exist only once jobs queue. Job and check names don't change, so rulesets don't either.

### The host runner

Only default-branch jobs may use it. Its runner group admits only the reviewed workflow files as
they are on `main`, so a pull request can't route itself there. That restriction, not the guard,
is what keeps it safe, because a pull request can edit the guard's caller. Verify it with a
throwaway workflow before re-enabling the runner, which is currently stopped.

### Static checks and coverage

Each static check stays its own job, so a failure names its cause. The suite runs once on Linux
(`test-linux`) and `coverage` judges its report (built).

### Every job runs on both kinds of runner

The same pinned tool versions, no host-only paths, and no reliance on a runner's local cache.
Step conditions test `runner.os`, never a matrix label.

### Windows and macOS, later

A job will send this work to real Windows and macOS machines. Those aren't single-use, so
running a pull request's code on one needs its own design first.

## 2. Mutation layout

Mutation starts only after `test-linux` and `coverage` pass (built). The rest is planned.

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

A scheduled workflow on GitHub-hosted runners, so it still runs when the host is down. It
watches the VM controller, through the age of queued VM jobs and the runners it registers, and
the host runner's listener.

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

A GitHub App used for nothing else. Its key is in a deployment environment that only the default
branch can use, so no pull request can read it.

| Permission | Level | For |
| --- | --- | --- |
| Repository variables | read and write | the fallback variable |
| Repository actions | read and write | list, cancel, re-run and dispatch runs |
| Organization self-hosted runners | read | runner registrations and the host listener |

### Limits

- GitHub can delay or drop scheduled runs, and disables schedules in a public repository after
  60 days without activity.
- Jobs that start on a VM and then fail (lost runner, bad image) aren't detected. The
  maintainer unsets `ENGSYS_VM_LABEL`.

## 5. Rollout

1. Coverage from the test run's report, and mutation after it (built).
2. Several shards per job, with counts from configuration.
3. The guard, the routing table, and pull request jobs off the host runner.
4. The monitor, its App and environment, and the canary; alert only for a week.
5. Set the VM label again, after confirming that **Require approval for all external
   contributors** is on for fork pull requests (SPEC §7.9).

Each step that changes `.github/` or `tools/ci/` needs the maintainer's merge bypass, with
updates to SPEC §7.9, ADR-001 T17 and `tests/tools/test_ci_runners.py`.

## Open points

- **Coverage job.** engsys asks for coverage in the test job; the maintainer chose a separate
  job for clearer failures. Built as a separate job.
- **`pull_request_target` gates** (`private-terms`, `ci-change-gate`, `promotion-source`). Their
  definition comes from `main`, so a pull request can't rewrite them, and they could count as
  default-branch jobs. Until agreed, row 7 doesn't list them.
- **Time on the VMs.** Moving every pull request job to the VMs puts many seconds-long jobs, each
  needing a fresh VM, onto a small pool.
- **Where the monitor runs.** A workflow on GitHub can't read the host's telemetry; a monitor on
  our own monitoring host can, but is another system to keep running.
