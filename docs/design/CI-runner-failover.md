# CI runner placement and failover

Status: **proposed**. Nothing here is built. The current behaviour is in
[CI-CD.md](../CI-CD.md).

## Goals

1. Run every Linux job on our own runners: a VM or the host runner.
2. Move CI to GitHub-hosted runners by itself when ours can't take jobs, and back again.
3. Never override a maintainer who switched our runners off.

The only planned exceptions are the Windows and macOS jobs, which we can't run yet.

## 1. Which jobs run where

**Rule: a job that runs the code under test runs on a VM. Every other Linux job runs on the
host runner.** "Runs the code" includes anything that executes something a pull request
controls: its tests, its scripts, its package build or its dependencies' install code.

| Job | Runner | Note |
| --- | --- | --- |
| `test-linux` (measures coverage) | VM | also takes `lint`'s package build check |
| `ppe` | VM, once a run has passed there | runs the product |
| `test-quality-types` | VM | runs changed tests |
| `mutation-plan`, `mutation-shard` | VM | run the package's tooling and tests |
| `record` (Linux, in `record-capacity`) | VM | runs the recording script |
| `lint`, `typecheck` | host | read the source |
| `bandit`, `pip-audit`, `trivy`, `gitleaks` | host | scanners |
| `contract-lint`, `ip-literals`, `pr-size`, `test-quality`, `ignore-lint`, `checksums` | host | read files |
| `coverage`, `td-test-ids`, `mutation`, `mutation-report`, `ci`, `security` | host | read reports |
| `private-terms`, `ci-change-gate`, `promotion-source`, `ppe-mirror` | host | already written to run `main`'s code |

`release` stays on GitHub-hosted runners for now: installers refuse an attestation from a
self-hosted runner (SPEC REQ-68a). Moving it means changing that requirement. `deploy` already
runs on its environment's own runner.

### Keeping the host runner safe

This repository is public, and the host runner is not a throwaway machine. GitHub runs a pull
request's own copy of a workflow, so the host's runner group must admit **only workflow files
as they are on `main`**. Then a pull request can't change what runs there.

- Host jobs live in workflows pinned to `main`: reusable workflows that `ci` and `security`
  call at `@main`, or the existing `pull_request_target` workflows.
- A host job takes its scripts, tool versions and tool settings from `main`. It reads the pull
  request's files and reports as data, and never installs the pull request's project.
- `typecheck` uses `main`'s settings, because mypy plugins are code. A pull request that
  changes `uv.lock` needs new dependencies, so its `typecheck` runs on a VM.
- A change to a host job therefore takes effect only after it merges.

**To verify before relying on it:** that a runner group limited to selected workflows accepts
jobs from a reusable workflow at `@main` when a pull request calls it, and refuses the caller's
own jobs; and that such a workflow can read the caller's variables and artifacts.

The host runner is currently stopped. It was paused while pull request code could run on it.

### Capacity

The VMs run 2 jobs at once. Mutation starts only after `test-linux` and `coverage`, so a pull
request that fails them uses no VM on shards, and one that passes starts mutation later. A pull request with no mutants needs about 8 VM minutes for tests,
5 for `ppe` and a few short jobs, so roughly 9 to 11 minutes on 2 VMs. Mutation can add up to 8
shards of up to 60 minutes each, which is 4 rounds. If that proves too slow, raise the VM limit
or run the shards side by side in one job; both need timing data first. These are estimates from
single runs.

The host runner takes one job at a time. Its jobs are mostly seconds long.

### Operating system

A proposed rule, not yet in the SPEC: CI's Linux runs the same release as the development host.
The VM image and the GitHub-hosted fallback would both follow it. Step conditions should test
`runner.os`, never the matrix text, so that pinning a release can't silently skip a step.

### Windows and macOS, later

Eventually a job will send this work to real Windows and macOS machines of ours. Those aren't
single-use, so running a pull request's code on one needs its own design first: how the machine
is returned to a clean state, and what it can reach.

## 2. Failover

### Why a monitor, not a job in the workflow

The pool creates a VM only when a job is queued for it, so there is normally no idle runner for
a routing job to find. The decision has to come from the pool's own health. The monitor runs on
a separate monitoring host, not on the machine it watches.

### Variables

| Variable | Written by | Meaning |
| --- | --- | --- |
| `ENGSYS_VM_LABEL` | the maintainer only | the manual switch: unset means never use VMs |
| `ENGSYS_VM_FAILOVER` | the monitor only | `true` means the pool is unhealthy |
| `ENGSYS_HOST_LABEL` | the maintainer only | the same manual switch for the host runner |
| `ENGSYS_HOST_FAILOVER` | the monitor only | `true` means the host runner is unhealthy |

```yaml
runs-on: ${{ vars.ENGSYS_VM_LABEL && vars.ENGSYS_VM_FAILOVER != 'true'
  && fromJSON(format('{{"group":"engsys-vm","labels":{0}}}', toJSON(vars.ENGSYS_VM_LABEL)))
  || 'ubuntu-26.04' }}
```

Host jobs use the same form with the host variables. Because each variable has one writer, the monitor can't undo a manual switch-off and needs no
memory of who switched.

### Signals

The controllers already publish these to Prometheus. Demand and running VMs cover everything
the pool serves.

| Condition | Test | For |
| --- | --- | --- |
| Controller silent | `engsys_vm_generated_timestamp_seconds` over 2 minutes old | 5 minutes |
| Stalled | `engsys_vm_demand > 0` and `engsys_vm_running == 0` | 5 minutes |
| Starved | oldest queued VM job over 30 minutes old, and no VM started in that time | at once |
| Host runner down | `engsys_runner_service_active == 0` for this repository's runner | 5 minutes |

A monitor that can't query Prometheus knows nothing: it alerts and changes nothing. A busy pool
keeps starting VMs, so it isn't starved. The thresholds are starting values.

### Actions

To fail over, for the pool or the host runner:

1. Set its failover variable to `true`.
2. On every pass while failed over, find this repository's runs with a job still **queued** for
   that runner. For each, check that its commit is still the pull request's head (or a commit
   on `main`), cancel it, wait until it has completed, then re-run all its jobs. An old commit's
   run is left alone: re-running it would cancel the newer one.
3. Alert the maintainer.

The monitor holds a lock, so passes never overlap, and records each run it cancels until that
run has been re-run, so a restart finishes the job. A job already running on a lost runner fails
by itself; the monitor re-runs only what it cancelled.

To fail back after 15 healthy minutes:

- **Host runner:** set `ENGSYS_HOST_FAILOVER=false`.
- **VMs:** first start a canary, a `vm-canary` workflow run by dispatch whose one job always
  targets the VM group. If it passes within 10 minutes of starting, set
  `ENGSYS_VM_FAILOVER=false`. If not, stay failed over; wait 1 hour, then 6 hours. Without the
  canary a pool that boots no VM would look healthy once nothing asks it for one.

With a label variable unset, the monitor only watches and alerts.

### Credential

A GitHub App used for nothing else, installed only on this repository:

| Repository permission | Level | For |
| --- | --- | --- |
| Variables | read and write | the failover flag |
| Actions | read and write | list, cancel, re-run and dispatch runs |
| Metadata | read | required by GitHub |

No organization permissions, contents access or webhook. The private key stays on the
monitoring host, readable only by the monitor's service user. Both write permissions reach
further than needed: they allow changing any repository variable, and disabling workflows or
deleting run logs.

### Where it lives

The monitor (a script and a 1-minute timer) lives with the monitoring configuration, outside
this repository, because it names hosts. This repository holds only the `runs-on` expression
and the canary workflow.

### Failure modes

| Failure | Effect | Cover |
| --- | --- | --- |
| Monitor stops | the flag keeps its last value | alert when its own heartbeat is stale |
| Monitoring host can't reach the pool host | alerts; no change | treated as unknown |
| GitHub API unavailable | no change | retry; alert |
| VMs start but jobs fail (lost runner, bad image) | **not detected** | the maintainer unsets `ENGSYS_VM_LABEL` |

## 3. Rollout

1. Give `coverage` the test run's report instead of running the suite again, and start mutation
   only after both.
2. Verify the runner group behaviour above with a throwaway workflow.
3. Move the host jobs into `main`-pinned workflows, and re-enable the host runner.
4. Add the failover variables to `runs-on`, and the canary workflow.
5. Create the App. Run the monitor in alert-only mode for a week, then let it act.
6. Set the label variables. Before that, confirm that **Require approval for all external
   contributors** is on for fork pull requests (SPEC §7.9).

Steps 1, 3 and 4 change `.github/`, so each needs the maintainer's merge bypass, and updates to
SPEC §7.9, ADR-001 T17 and `tests/tools/test_ci_runners.py`.

## Open decisions

- Whether `release` should move, which means changing REQ-68a.
- The thresholds under Signals.
- Whether to detect jobs that fail on a VM, which needs the monitor to read job results.
