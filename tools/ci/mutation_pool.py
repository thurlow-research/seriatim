#!/usr/bin/env python3
"""Run the mutation shards of one plan side by side in one job (#458). Standard library only.

    mutation_pool.py shards --plan-file P --out-dir D --work-dir W --workers N
    mutation_pool.py reports --plan-file P --counts-dir D --out-dir R --work-dir W --workers N
                             --job-end EPOCH

The hosted gate runs each shard in a job of its own. A self-hosted runner takes one job at a
time, so the same shards run here as N workers in one job. `mutation.py --shard` edits the
package's `pyproject.toml` and stages `tests/` and `mutants/` inside the checkout, so no two
shards may share one. Each shard gets its own `git worktree` of the checked-out commit, with
its own locked environment, and runs exactly the command the hosted job runs. The reports are
the ones the hosted shards write, so the merge job needs no change to read them.

The runner's firewall gives a job no loopback, which the node tests need, so each shard and each
survivor report runs under `engsys-loopback --` (#467): a private IPv4 and IPv6 loopback for that
command alone, so the shards may reuse the same ports without meeting each other or the host.
The wrapped command has no other network, so it runs on the environment `uv sync --locked` made:
UV_NO_SYNC=1 and UV_OFFLINE=1 are in its environment, so the `uv run` calls that mutation.py makes
itself, after it rewrites `pyproject.toml` (which would make uv rebuild the package and ask the
package index), neither sync nor reach out. The worktree, the sync, the checkout and the artifact
steps stay outside it. The listener needs ENGSYS_PRIVATE_LOOPBACK=true; `main` checks that the
launcher is on the PATH.

`shards` fails if any shard fails or leaves no report; the others still run. `reports` is the
optional survivor report (#324): it never fails the job.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MAX_WORKERS = 8
MAX_CHILDREN = 64  # the most mutation.py accepts for MUTATION_MAX_CHILDREN
LAUNCHER = "engsys-loopback"  # the runner toolkit's private-loopback launcher
NO_NETWORK_ENV = ["UV_NO_SYNC=1", "UV_OFFLINE=1"]  # inherited by every nested `uv run`

Runner = Callable[[list[str], Path, Path], int]


def run(cmd: list[str], cwd: Path, log: Path) -> int:
    """Run cmd in cwd with its output in log; the exit code."""
    with log.open("ab") as out:
        return subprocess.run(
            cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, check=False
        ).returncode


def shard_count(plan_file: Path) -> int:
    try:
        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        n = len(plan["shards"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"::error::the plan can't be read ({type(e).__name__})") from None
    if not 0 < n <= MAX_WORKERS:
        raise SystemExit(f"::error::the plan has {n} shards, not 1 to {MAX_WORKERS}")
    return n


def available_cpus() -> int:
    """The CPUs this process may run on (a cpuset or taskset counts), else the host's."""
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def workers_for(requested: int, shards: int) -> int:
    if not 1 <= requested <= MAX_WORKERS:
        raise SystemExit(f"::error::workers must be 1 to {MAX_WORKERS}, not {requested}")
    return min(requested, shards)


def workspace(work_dir: Path, index: int) -> Path:
    return work_dir / f"shard-{index}"


WORKTREE_LOCK = threading.Lock()  # one `git worktree add` at a time: they share one .git


def create_workspace(source: Path, work_dir: Path, index: int, runner: Runner) -> int:
    """A detached worktree of the checked-out commit, with its own locked environment."""
    path = workspace(work_dir, index)
    log = work_dir / f"shard-{index}.log"
    with WORKTREE_LOCK:
        rc = runner(
            ["git", "-C", str(source), "worktree", "add", "--detach", str(path), "HEAD"],
            source,
            log,
        )
    return rc or runner(["uv", "sync", "--locked"], path, log)


def private_loopback(cmd: list[str]) -> list[str]:
    """cmd under the launcher: its own loopback, and no network beyond it."""
    return [LAUNCHER, "--", *cmd]


def launcher_missing(which: Callable[[str], str | None] | None = None) -> bool:
    return (which or shutil.which)(LAUNCHER) is None


def shard_command(index: int, plan_file: Path, out: Path, children: int) -> list[str]:
    """The hosted job's command, with the CPUs split between the workers (MUTATION_MAX_CHILDREN,
    read by mutation.py): mutmut would start one test process per CPU in each of them."""
    return private_loopback([
        "env", *NO_NETWORK_ENV, f"MUTATION_MAX_CHILDREN={children}",
        "uv", "run", "--frozen", "--no-sync", "python", "-I", "tools/ci/mutation.py",
        "--shard", str(index), "--plan-file", str(plan_file), "--out", str(out),
    ])  # fmt: skip


def report_command(
    index: int, plan_file: Path, counts: Path, out: Path, job_end: float
) -> list[str]:
    return private_loopback([
        "env", *NO_NETWORK_ENV,
        "uv", "run", "--frozen", "--no-sync", "python", "-I", "tools/ci/mutation.py",
        "--shard-report", str(index), "--plan-file", str(plan_file),
        "--counts-file", str(counts), "--out", str(out), "--job-end", str(job_end),
    ])  # fmt: skip


_SHOW_LOCK = threading.Lock()


def show(log: Path, title: str, rc: int, notes: tuple[str, ...] = ()) -> None:
    """Print one shard's log as one group: workers call this at once, and groups don't nest.
    The worker's own annotations (`notes`) go inside its group, so a failure is never
    attached to another shard's group (#458 F3)."""
    body = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    with _SHOW_LOCK:
        if body and not body.endswith("\n"):  # a cut-off last line must not swallow the marker
            body += "\n"
        sys.stdout.write(f"::group::{title} (exit {rc})\n{body}")
        for note in notes:
            sys.stdout.write(f"{note}\n")
        sys.stdout.write("::endgroup::\n")
        sys.stdout.flush()


def run_shards(
    plan_file: Path, out_dir: Path, work_dir: Path, workers: int, source: Path, runner: Runner = run
) -> int:
    n = shard_count(plan_file)
    cpus = available_cpus()
    active = min(workers_for(workers, n), cpus)  # never more shard commands than CPUs
    children = min(MAX_CHILDREN, max(1, cpus // active))
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("shard-*.json"):  # a report left by an earlier job isn't this run's
        stale.unlink()
    runner(["git", "-C", str(source), "worktree", "prune"], source, work_dir / "prune.log")

    def one(index: int) -> int:
        log = work_dir / f"shard-{index}.log"
        out = out_dir / f"shard-{index}.json"
        notes: list[str] = []
        try:
            rc = create_workspace(source, work_dir, index, runner)
            if rc == 0:
                rc = runner(
                    shard_command(index, plan_file.resolve(), out.resolve(), children),
                    workspace(work_dir, index),
                    log,
                )
        except OSError as exc:  # a process that did not start fails this shard, not the pool
            notes.append(f"::error::shard {index} could not start a process ({exc})")
            rc = 1
        if rc == 0 and not out.is_file():
            notes.append(f"::error::shard {index} exited 0 but wrote no report")
            rc = 1
        show(log, f"shard {index}", rc, tuple(notes))
        return rc

    with ThreadPoolExecutor(max_workers=active) as pool:
        codes = list(pool.map(one, range(n)))
    bad = [i for i, rc in enumerate(codes) if rc]
    if bad:
        print(f"::error::shard(s) {bad} failed")
        return 1
    return 0


def run_reports(
    plan_file: Path,
    counts_dir: Path,
    out_dir: Path,
    work_dir: Path,
    workers: int,
    job_end: float,
    runner: Runner = run,
) -> int:
    """The survivor report of each shard, in the workspace its counts came from. Report only:
    a failure is a warning, never the job's result."""
    n = shard_count(plan_file)
    out_dir.mkdir(parents=True, exist_ok=True)

    def one(index: int) -> None:
        log = work_dir / f"report-{index}.log"
        counts = counts_dir / f"shard-{index}.json"
        out = out_dir / f"survivors-{index}.json"
        cmd = report_command(index, plan_file.resolve(), counts.resolve(), out.resolve(), job_end)
        notes: list[str] = []
        try:
            rc = runner(cmd, workspace(work_dir, index), log)
        except OSError as exc:  # a process that did not start is this shard's failure only
            rc = 1
            notes.append(f"::warning::the survivor report of shard {index} did not start ({exc})")
        else:
            if rc:
                notes.append(f"::warning::the survivor report of shard {index} failed (exit {rc})")
        show(log, f"survivors {index}", rc, tuple(notes))

    with ThreadPoolExecutor(max_workers=workers_for(workers, n)) as pool:
        list(pool.map(one, range(n)))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("mode", choices=("shards", "reports"))
    ap.add_argument("--plan-file", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--work-dir", type=Path, required=True)
    ap.add_argument("--counts-dir", type=Path)
    ap.add_argument("--workers", type=int, required=True)
    ap.add_argument("--job-end", type=float)
    a = ap.parse_args(argv)
    if a.mode == "reports" and (a.counts_dir is None or a.job_end is None):
        print("::error::reports needs --counts-dir and --job-end")
        return 2
    if launcher_missing():
        missing = (
            f"{LAUNCHER} is not on the PATH: the runner's listener needs "
            "ENGSYS_PRIVATE_LOOPBACK=true (the installer's --configure-loopback)"
        )
        if a.mode == "reports":  # report only: never the job's result
            print(f"::warning::no survivor report: {missing}")
            return 0
        print(f"::error::{missing}")
        return 1
    if a.mode == "shards":
        return run_shards(a.plan_file, a.out_dir, a.work_dir, a.workers, Path.cwd())
    if a.counts_dir is None or a.job_end is None:
        print("::error::reports needs --counts-dir and --job-end")
        return 2
    return run_reports(a.plan_file, a.counts_dir, a.out_dir, a.work_dir, a.workers, a.job_end)


if __name__ == "__main__":
    sys.exit(main())
