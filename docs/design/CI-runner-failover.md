# CI runner placement and failover

Status: **proposed**. Nothing here is built. The current behaviour is in
[CI-CD.md](../CI-CD.md).

## Goals

1. Use the VM pool only for jobs that need its environment.
2. Move CI to GitHub-hosted runners by itself when the pool can't take jobs, and back again.
3. Never override a maintainer who switched the pool off.

## 1. Which jobs run where

**Rule: a job runs on a VM only if it runs the product or its tests.** Everything else runs on a
GitHub-hosted runner.

This is about matching the deployment environment and saving pool capacity. It isn't an
isolation rule: a GitHub-hosted runner is a safe place to run a pull request's code. Standard
GitHub-hosted runners cost nothing for a public repository, and the pool runs only 2 VMs.

| Job | Runner | Why |
| --- | --- | --- |
| `test` (Linux, with coverage) | VM | runs the suite |
| `ppe` | VM, once a run has passed there | runs the product |
| `test-quality-types` | VM | runs changed tests |
| `record` (Linux, in `record-capacity`) | VM | runs the scripts on a real network |
| `mutation-shard` | **GitHub-hosted** (exception, below) | runs tests, up to 8 at once |
| `lint`, `typecheck`, `contract-lint`, `ip-literals`, `pr-size`, `test-quality` | GitHub-hosted | read the source |
| `td-test-ids`, `mutation-plan`, `mutation`, `mutation-report`, `ci` | GitHub-hosted | read reports and plans |
| every `security` job, `gitleaks`, `checksums` | GitHub-hosted | scan or compare files |
| `private-terms` | GitHub-hosted | **holds a secret**, which shouldn't reach a self-hosted machine |
| `ci-change-gate` | GitHub-hosted | a merge gate must not depend on the pool |

**The mutation exception.** By the rule, shards belong on VMs. But a pull request can need 8 of
them, each allowed 60 minutes, and 2 VMs would run them in 4 rounds while everything else
waits. A mutation score measures the tests, not the operating system, so the recommendation is
to keep shards hosted. The alternative is one VM job that runs all shards side by side on its
4 vCPUs; it needs timing data first.

**Operating system.** SPEC §7.9 locks CI's Linux release to the development host's. GitHub-hosted
Linux jobs should therefore name a release (`ubuntu-26.04`) instead of `ubuntu-latest`, which
moves when GitHub moves it. The VM image follows the same rule.

**Coverage.** The coverage gates move into `test`'s Linux run, so the suite runs once. The cost
is that Linux tests always run instrumented; Windows and macOS still run them without.

### Parallel work and expected time

The VM jobs don't depend on each other, so they can run at the same time, two at a time. Rough
times for a pull request with no mutants, from single-run job durations (suite about 8 minutes,
behaviour tests about 5, a gap of about 50 seconds between jobs on a VM):

| Arrangement | VM jobs per run | Time on 2 VMs |
| --- | --- | --- |
| Every Linux job on a VM, separate coverage | about 20 | about 18 minutes |
| This design | 3 or 4 | about 9 minutes |

Windows tests take about 12 to 15 minutes on GitHub-hosted runners, so under this design Linux
is no longer the slowest part. Two pull requests at once roughly double the VM wait.

## 2. Failover

### Why a monitor, not a job in the workflow

The pool creates a VM only when a job is queued for it, so there is normally no idle runner for
a routing job to find. The decision has to come from the pool's own health. The monitor runs on
a separate monitoring host, not on the machine it watches.

### Two variables

| Variable | Written by | Meaning |
| --- | --- | --- |
| `ENGSYS_VM_LABEL` | the maintainer only | the manual switch: unset means never use VMs |
| `ENGSYS_VM_FAILOVER` | the monitor only | `true` means the pool is unhealthy |

```yaml
runs-on: ${{ vars.ENGSYS_VM_LABEL && vars.ENGSYS_VM_FAILOVER != 'true'
  && fromJSON(format('{{"group":"engsys-vm","labels":{0}}}', toJSON(vars.ENGSYS_VM_LABEL)))
  || 'ubuntu-26.04' }}
```

Because each variable has one writer, the monitor can't undo a manual switch-off and needs no
memory of who switched.

### Signals

The pool controller already publishes these to Prometheus. They cover every repository the pool
serves.

| Condition | Test | For |
| --- | --- | --- |
| Controller silent | `engsys_vm_generated_timestamp_seconds` older than 2 minutes, or missing | at once |
| Stalled | `engsys_vm_demand > 0` and `engsys_vm_running == 0` | 5 minutes |
| Starved | `engsys_vm_demand > 0` and the oldest queued job is over 30 minutes old | at once |

A busy pool isn't unhealthy: jobs waiting behind two running VMs trip only the last condition.
The thresholds are starting values.

### Actions

To fail over:

1. Set `ENGSYS_VM_FAILOVER=true`.
2. For each unfinished run of this repository with a job asking for the VM group: cancel it,
   wait until it has completed, then re-run all its jobs. Re-running too early is refused.
3. Alert the maintainer.

To fail back, after 15 healthy minutes:

1. Start a canary: a new `vm-canary` workflow, run by dispatch, whose one job always targets the
   VM group, whatever `ENGSYS_VM_FAILOVER` says.
2. If it passes within 10 minutes, set `ENGSYS_VM_FAILOVER=false`. If not, cancel it and stay
   failed over. Wait 1 hour before the next try, then 6 hours.

The canary is needed because a failed-over repository sends the pool no work: a pool that
boots no VM would otherwise look healthy, and CI would flap.

With `ENGSYS_VM_LABEL` unset the monitor only watches and alerts.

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
| Monitoring host can't reach the pool host | CI moves to GitHub needlessly | harmless |
| GitHub API unavailable | no change | retry; alert |
| VMs start but jobs fail (lost runner, bad image) | **not detected** | the maintainer unsets `ENGSYS_VM_LABEL` |

## 3. Rollout

1. Fold coverage into `test`.
2. Move jobs to their runners (section 1) and pin `ubuntu-26.04`.
3. Add `ENGSYS_VM_FAILOVER` to `runs-on`, and the canary workflow.
4. Create the App. Run the monitor in alert-only mode for a week, then let it act.
5. Set `ENGSYS_VM_LABEL` again. Before that, set **Settings → Actions → General → Require
   approval for all external contributors**, since fork pull requests can otherwise reach the
   VMs.

Steps 1 to 3 change `.github/`, so each needs the maintainer's merge bypass.

## Open decisions

- Accept the mutation exception, or keep every test-running job on the VMs.
- The thresholds under Signals.
- Whether to detect jobs that fail on a VM, which needs the monitor to read job results.
