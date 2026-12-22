"""Tests for running the mutation shards side by side in one job (#458; TD-slice-1 Appendix B)."""

from __future__ import annotations

import importlib.util
import json
import re
import threading
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("mutation_pool", ROOT / "tools/ci/mutation_pool.py")
assert spec is not None and spec.loader is not None
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)
REAL_CPUS = pool.available_cpus


def plan_file(tmp_path: Path, n: Any) -> Any:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps({"shards": [{} for _ in range(n)]}))
    return p


@pytest.fixture(autouse=True)
def _sixteen_cpus(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pool caps its workers at the CPUs; the tests must not depend on the test host's."""
    monkeypatch.setattr(pool, "available_cpus", lambda: 16)


class Fake:
    """A runner that records each command, how many ran at once, and writes shard reports."""

    def __init__(self, fail: Any = (), silent: Any = ()) -> None:
        self.fail, self.silent = set(fail), set(silent)
        self.calls: list[tuple[list[str], Path]] = []
        self.live = self.peak = 0
        self.shards_live = self.shards_peak = 0  # inside the shard command only, not setup
        self.met = True  # every shard that waited at the gate met another one there
        self.lock = threading.Lock()
        self.gate = threading.Barrier(2, timeout=0.5)

    def __call__(self, cmd: Any, cwd: Any, log: Any) -> Any:
        with self.lock:
            self.calls.append((cmd, cwd))
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            log.write_text(f"log of {cmd[0]}\n")
            if "--shard" in cmd:
                index = int(cmd[cmd.index("--shard") + 1])
                with self.lock:
                    self.shards_live += 1
                    self.shards_peak = max(self.shards_peak, self.shards_live)
                try:
                    self.gate.wait()  # two shards must be inside at the same time
                except threading.BrokenBarrierError:
                    self.met = False
                finally:
                    with self.lock:
                        self.shards_live -= 1
                if index in self.fail:
                    return 3
                if index not in self.silent:
                    Path(cmd[cmd.index("--out") + 1]).write_text("{}")
            return 0
        finally:
            with self.lock:
                self.live -= 1


def shard_calls(fake: Any) -> Any:
    return [(c, d) for c, d in fake.calls if "--shard" in c]


def test_every_shard_runs_in_a_workspace_of_its_own_and_their_reports_are_kept(
    tmp_path: Path,
) -> None:
    fake = Fake()
    rc = pool.run_shards(
        plan_file(tmp_path, 4), tmp_path / "out", tmp_path / "w", 4, tmp_path, fake
    )
    assert rc == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        f"shard-{i}.json" for i in range(4)
    ]
    dirs = sorted(d.name for _, d in shard_calls(fake))
    assert dirs == [f"shard-{i}" for i in range(4)]  # one workspace each, none shared
    sync = [c for c, _ in fake.calls if c[:2] == ["uv", "sync"]]
    adds = [c for c, _ in fake.calls if c[:5] == ["git", "-C", str(tmp_path), "worktree", "add"]]
    assert len(sync) == len(adds) == 4 and all("--locked" in c for c in sync)
    for cmd, _ in shard_calls(fake):  # the hosted job's command, in the same form
        assert cmd[:2] == [pool.LAUNCHER, "--"]  # the launcher, then the hosted job's command
        assert cmd[2:5] == ["env", "UV_NO_SYNC=1", "UV_OFFLINE=1"]
        assert cmd[5].startswith("MUTATION_MAX_CHILDREN=")
        assert cmd[6:14] == [
            "uv",
            "run",
            "--frozen",
            "--no-sync",
            "python",
            "-I",
            "tools/ci/mutation.py",
            "--shard",
        ]
        assert Path(cmd[cmd.index("--plan-file") + 1]).is_absolute()


def test_no_more_than_the_requested_workers_run_at_once(tmp_path: Path) -> None:
    fake = Fake()
    fake.gate = threading.Barrier(1)  # no rendezvous: the upper bound doesn't depend on timing
    rc = pool.run_shards(
        plan_file(tmp_path, 8), tmp_path / "out", tmp_path / "w", 3, tmp_path, fake
    )
    assert rc == 0 and fake.peak <= 3
    assert len(shard_calls(fake)) == 8


def test_the_active_shards_never_exceed_the_cpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limits: list[int] = []
    real = pool.ThreadPoolExecutor

    def recording(max_workers: int) -> Any:
        limits.append(max_workers)  # the executor's own limit, not a timing observation
        return real(max_workers=max_workers)

    monkeypatch.setattr(pool, "ThreadPoolExecutor", recording)
    monkeypatch.setattr(pool, "available_cpus", lambda: 1)
    fake = Fake()
    fake.gate = threading.Barrier(1)
    rc = pool.run_shards(plan_file(tmp_path, 8), tmp_path / "o", tmp_path / "w", 8, tmp_path, fake)
    assert rc == 0 and limits == [1] and len(shard_calls(fake)) == 8
    monkeypatch.setattr(pool, "available_cpus", lambda: 3)
    fake = Fake()
    fake.gate = threading.Barrier(1)
    pool.run_shards(plan_file(tmp_path, 8), tmp_path / "o2", tmp_path / "w2", 8, tmp_path, fake)
    assert limits == [1, 3] and fake.shards_peak <= 3
    assert all(c[5] == "MUTATION_MAX_CHILDREN=1" for c, _ in shard_calls(fake))


def test_a_process_that_cannot_start_fails_that_shard_by_name_and_the_others_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake()
    fake.gate = threading.Barrier(1)

    def runner(cmd: Any, cwd: Any, log: Any) -> Any:
        if cmd[:2] == ["uv", "sync"] and cwd.name == "shard-1":
            raise FileNotFoundError("uv")
        return fake(cmd, cwd, log)

    rc = pool.run_shards(
        plan_file(tmp_path, 3), tmp_path / "out", tmp_path / "w", 3, tmp_path, runner
    )
    out = capsys.readouterr().out
    assert rc == 1 and re.search(r"::error::shard 1\b.*start", out) and "[1]" in out
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["shard-0.json", "shard-2.json"]
    out_lines = out.splitlines()
    g1 = next(i for i, ln in enumerate(out_lines) if ln.startswith("::group::shard 1"))
    inside = out_lines[g1 : out_lines.index("::endgroup::", g1)]
    assert len([ln for ln in inside if ln.startswith("::error::shard 1 could not")]) == 1


def test_a_failed_shard_fails_the_job_but_the_others_still_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake(fail={1})
    rc = pool.run_shards(
        plan_file(tmp_path, 3), tmp_path / "out", tmp_path / "w", 3, tmp_path, fake
    )
    assert rc == 1
    assert len(shard_calls(fake)) == 3
    out = capsys.readouterr().out
    assert "::error::" in out and "[1]" in out and "(exit 3)" in out
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["shard-0.json", "shard-2.json"]


def test_a_shard_that_writes_no_report_fails_even_with_exit_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = pool.run_shards(
        plan_file(tmp_path, 2), tmp_path / "out", tmp_path / "w", 2, tmp_path, Fake(silent={0})
    )
    out = capsys.readouterr().out
    assert rc == 1 and "::error::" in out and "shard 0" in out


def test_a_workspace_that_cannot_be_made_fails_its_shard_and_runs_nothing_in_it(
    tmp_path: Path,
) -> Any:
    calls: list[Any] = []

    def runner(cmd: Any, cwd: Any, log: Any) -> Any:
        calls.append(cmd)
        return 9 if cmd[:2] == ["uv", "sync"] else 0

    rc = pool.run_shards(
        plan_file(tmp_path, 2), tmp_path / "out", tmp_path / "w", 2, tmp_path, runner
    )
    assert rc == 1 and not list((tmp_path / "out").iterdir())
    assert any(c[:2] == ["uv", "sync"] for c in calls)
    assert not [c for c in calls if "--shard" in c]


@pytest.mark.parametrize("n", [0, 9])
def test_a_plan_with_no_or_too_many_shards_is_refused(tmp_path: Path, n: Any) -> None:
    with pytest.raises(SystemExit) as e:
        pool.shard_count(plan_file(tmp_path, n))
    assert str(e.value).startswith("::error::")


@pytest.mark.parametrize("text", ["", "[", "{}", '{"shards": 3}', '{"shards": null}'])
def test_an_unreadable_plan_is_refused(tmp_path: Path, text: Any) -> None:
    p = tmp_path / "plan.json"
    p.write_text(text)
    for path in (p, tmp_path / "missing.json"):
        with pytest.raises(SystemExit) as e:
            pool.shard_count(path)
        assert str(e.value).startswith("::error::")


def test_the_worker_count_is_checked_and_capped_by_the_shards() -> None:
    assert pool.workers_for(8, 3) == 3 and pool.workers_for(2, 8) == 2
    for bad in (0, -1, 9):
        with pytest.raises(SystemExit) as e:
            pool.workers_for(bad, 4)
        assert str(e.value).startswith("::error::")


def test_the_survivor_reports_run_in_the_shards_workspaces_and_never_fail_the_job(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Any:
    counts = tmp_path / "counts"
    counts.mkdir()
    seen = []

    def runner(cmd: Any, cwd: Any, log: Any) -> Any:
        seen.append((cmd, cwd))
        return 5 if "1" == cmd[cmd.index("--shard-report") + 1] else 0

    rc = pool.run_reports(
        plan_file(tmp_path, 3), counts, tmp_path / "r", tmp_path / "w", 2, 1234.5, runner
    )
    assert rc == 0
    assert sorted(d.name for _, d in seen) == ["shard-0", "shard-1", "shard-2"]
    for cmd, _ in seen:
        assert cmd[cmd.index("--job-end") + 1] == "1234.5"
        k = cmd[cmd.index("--shard-report") + 1]
        assert cmd[cmd.index("--counts-file") + 1] == str(counts / f"shard-{k}.json")
    out = capsys.readouterr().out
    assert out.count("::warning::") == 1 and "(exit 5)" in out
    out_lines = out.splitlines()
    g1 = next(i for i, ln in enumerate(out_lines) if ln.startswith("::group::survivors 1"))
    inside = out_lines[g1 : out_lines.index("::endgroup::", g1)]
    assert len([ln for ln in inside if ln.startswith("::warning::")]) == 1


def test_a_report_process_that_does_not_start_is_that_shards_warning_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    counts = tmp_path / "counts"
    counts.mkdir()
    seen: list[str] = []

    def runner(cmd: Any, cwd: Any, log: Any) -> Any:
        shard = cmd[cmd.index("--shard-report") + 1]
        if shard == "1":
            raise OSError("cannot start")
        seen.append(shard)
        return 0

    rc = pool.run_reports(
        plan_file(tmp_path, 3), counts, tmp_path / "r", tmp_path / "w", 2, 1.0, runner
    )
    assert rc == 0
    assert sorted(seen) == ["0", "2"]
    out = capsys.readouterr().out
    flagged = [ln for ln in out.splitlines() if ln.startswith("::warning::")]
    assert len(flagged) == 1
    assert "shard 1" in flagged[0]


def test_main_runs_the_two_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []

    def shards(*a: Any) -> int:
        calls.append(("shards", a))
        return 0

    def reports(*a: Any) -> int:
        calls.append(("reports", a))
        return 0

    monkeypatch.setattr(pool.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(pool, "run_shards", shards)
    monkeypatch.setattr(pool, "run_reports", reports)
    base = ["--plan-file", "p", "--out-dir", "o", "--work-dir", "w", "--workers", "2"]
    assert pool.main(["shards", *base]) == 0
    assert pool.main(["reports", *base]) == 2  # needs --counts-dir and --job-end
    assert pool.main(["reports", *base, "--counts-dir", "c", "--job-end", "9"]) == 0
    assert [c[0] for c in calls] == ["shards", "reports"]
    assert calls[1][1][5] == 9.0


def test_the_workspaces_are_real_worktrees_of_the_checked_out_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """git itself makes each workspace; only the locked sync and the gate are stood in for."""
    import subprocess
    import sys

    repo = tmp_path / "repo"
    repo.mkdir()
    git = [
        "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
        "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
    ]  # fmt: skip
    subprocess.run([*git, "init", "-q", str(repo)], check=True)
    (repo / "marker.txt").write_text("tracked")
    subprocess.run([*git, "-C", str(repo), "add", "."], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-qm", "c"], check=True)
    (repo / "untracked.txt").write_text("not in a worktree")

    code = (
        "import pathlib, sys; out = pathlib.Path(sys.argv[2]);"
        "out.write_text(pathlib.Path('marker.txt').read_text() + pathlib.Path.cwd().name)"
    )
    monkeypatch.setattr(
        pool,
        "shard_command",
        lambda i, plan, out, children: [sys.executable, "-c", code, str(i), str(out)],
    )

    def runner(cmd: Any, cwd: Any, log: Any) -> Any:
        return 0 if cmd[:2] == ["uv", "sync"] else pool.run(cmd, cwd, log)

    plan = plan_file(tmp_path, 3)
    rc = pool.run_shards(plan, tmp_path / "out", tmp_path / "w", 3, repo, runner)
    assert rc == 0
    for i in range(3):
        assert (tmp_path / "out" / f"shard-{i}.json").read_text() == f"trackedshard-{i}"
        assert not (tmp_path / "w" / f"shard-{i}" / "untracked.txt").exists()


def test_the_cpus_are_split_between_the_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool, "available_cpus", lambda: 16)
    for workers, shards, children in ((8, 8, 2), (4, 8, 4), (8, 2, 8), (8, 1, 16)):
        fake = Fake()
        fake.gate = threading.Barrier(1)
        plan = plan_file(tmp_path, shards)
        pool.run_shards(plan, tmp_path / "o", tmp_path / "w", workers, tmp_path, fake)
        for cmd, _ in shard_calls(fake):
            assert cmd[5] == f"MUTATION_MAX_CHILDREN={children}"
    monkeypatch.setattr(pool, "available_cpus", lambda: 1)
    fake = Fake()
    fake.gate = threading.Barrier(1)
    pool.run_shards(plan_file(tmp_path, 8), tmp_path / "o", tmp_path / "w", 8, tmp_path, fake)
    assert shard_calls(fake)[0][0][5] == "MUTATION_MAX_CHILDREN=1"  # never zero


def test_a_report_left_by_an_earlier_job_is_removed_before_the_shards_run(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "shard-0.json").write_text("{}")
    (out / "other.txt").write_text("kept")
    # shard 0 writes no report this time: the old file must not stand in for one
    rc = pool.run_shards(plan_file(tmp_path, 1), out, tmp_path / "w", 1, tmp_path, Fake(silent={0}))
    assert rc == 1
    assert not (out / "shard-0.json").exists() and (out / "other.txt").exists()


def test_the_worktrees_are_added_one_at_a_time(tmp_path: Path) -> None:
    live = peak = 0
    lock = threading.Lock()

    def runner(cmd: list[str], cwd: Path, log: Path) -> int:
        nonlocal live, peak
        if cmd[3:5] == ["worktree", "add"]:
            with lock:
                live += 1
                peak = max(peak, live)
            threading.Event().wait(0.02)
            with lock:
                live -= 1
        elif "--shard" in cmd:
            Path(cmd[cmd.index("--out") + 1]).write_text("{}")
        return 0

    plan = plan_file(tmp_path, 6)
    assert pool.run_shards(plan, tmp_path / "o", tmp_path / "w", 6, tmp_path, runner) == 0
    assert peak == 1


def test_two_shards_really_run_at_the_same_time(tmp_path: Path) -> None:
    fake = Fake()
    # A generous deadlock bound, not a scheduling assumption: a slow peer still arrives, and
    # only workers that never overlap would leave the barrier waiting.
    fake.gate = threading.Barrier(2, timeout=30)
    rc = pool.run_shards(plan_file(tmp_path, 4), tmp_path / "o", tmp_path / "w", 2, tmp_path, fake)
    assert rc == 0 and fake.met and fake.shards_peak == 2


def test_one_worker_runs_the_shards_one_after_the_other(tmp_path: Path) -> None:
    fake = Fake()
    fake.gate = threading.Barrier(1)
    rc = pool.run_shards(plan_file(tmp_path, 3), tmp_path / "o", tmp_path / "w", 1, tmp_path, fake)
    assert rc == 0 and fake.shards_peak == 1 and len(shard_calls(fake)) == 3


def test_the_child_count_never_exceeds_what_the_gate_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool, "available_cpus", lambda: 256)
    fake = Fake()
    fake.gate = threading.Barrier(1)
    pool.run_shards(plan_file(tmp_path, 1), tmp_path / "o", tmp_path / "w", 1, tmp_path, fake)
    value = shard_calls(fake)[0][0][5].split("=")[1]
    assert int(value) == pool.MAX_CHILDREN
    mutation = importlib.util.spec_from_file_location("m", ROOT / "tools/ci/mutation.py")
    assert mutation is not None and mutation.loader is not None
    module = importlib.util.module_from_spec(mutation)
    mutation.loader.exec_module(module)
    monkeypatch.setenv("MUTATION_MAX_CHILDREN", value)
    assert module.max_children() == ["--max-children", value]  # the consumer takes it


def test_the_cpus_are_the_ones_the_process_may_use(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool, "available_cpus", REAL_CPUS)
    monkeypatch.setattr(pool.os, "sched_getaffinity", lambda pid: {0, 1, 2}, raising=False)
    assert pool.available_cpus() == 3
    monkeypatch.delattr(pool.os, "sched_getaffinity", raising=False)
    monkeypatch.setattr(pool.os, "cpu_count", lambda: 6)
    assert pool.available_cpus() == 6
    monkeypatch.setattr(pool.os, "cpu_count", lambda: None)
    assert pool.available_cpus() == 1


def test_each_shards_log_is_printed_as_one_unbroken_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """F5: groups from concurrent workers must not interleave their markers and bodies."""
    logs = []
    for i in range(6):
        log = tmp_path / f"{i}.log"
        log.write_text(f"body {i}\n" * 50)
        logs.append(log)
    threads = [
        threading.Thread(target=pool.show, args=(log, f"shard {i}", 0))
        for i, log in enumerate(logs)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 6 * 52
    for start in range(0, len(lines), 52):
        block = lines[start : start + 52]
        assert block[0].startswith("::group::shard ") and block[-1] == "::endgroup::"
        assert len(set(block[1:-1])) == 1


def test_the_group_is_closed_on_its_own_line_after_a_cut_off_last_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = tmp_path / "cut.log"
    log.write_text("complete\npartial")
    pool.show(log, "shard 0", 1)
    pool.show(tmp_path / "missing.log", "shard 1", 0)
    lines = capsys.readouterr().out.splitlines()
    assert lines[1:4] == ["complete", "partial", "::endgroup::"]
    assert lines[0].startswith("::group::shard 0") and lines[0].endswith("(exit 1)")
    assert lines[5] == "::endgroup::" and len(lines) == 6
    assert lines[4].startswith("::group::shard 1")


def test_a_workers_annotations_stay_inside_its_own_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#458 F3: shard 1's error lands in shard 1's group, with shard 0's group held open."""
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"shards": [["a"], ["b"]]}))
    paused = threading.Event()
    release = threading.Event()
    real_show = pool.show

    def slow_show(log: Path, title: str, rc: int, notes: tuple[str, ...] = ()) -> None:
        if title == "shard 0":
            paused.set()
            release.wait(5)
        real_show(log, title, rc, notes)

    def runner(cmd: list[str], cwd: Path, log: Path) -> int:
        log.write_text("body\n")
        if "--shard" in cmd and cmd[cmd.index("--shard") + 1] == "0":
            Path(cmd[cmd.index("--out") + 1]).write_text("{}")
        return 0  # shard 1 exits 0 and writes nothing

    monkeypatch.setattr(pool, "show", slow_show)
    t = threading.Thread(
        target=pool.run_shards,
        args=(plan, tmp_path / "out", tmp_path / "work", 2, tmp_path, runner),
    )
    t.start()
    paused.wait(5)
    release.set()
    t.join()
    lines = capsys.readouterr().out.splitlines()
    start = lines.index("::group::shard 1 (exit 1)")
    end = lines.index("::endgroup::", start)
    inside = lines[start + 1 : end]
    assert len(inside) == 2
    assert inside[1].startswith("::error::shard 1 exited 0")
    g0 = next(i for i, ln in enumerate(lines) if ln.startswith("::group::shard 0"))
    assert len(lines[g0 + 1 : lines.index("::endgroup::", g0)]) == 1


def test_the_survivor_report_warning_is_inside_its_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"shards": [["a"]]}))
    (tmp_path / "w").mkdir()

    def runner(cmd: list[str], cwd: Path, log: Path) -> int:
        log.write_text("body\n")
        return 5

    pool.run_reports(plan, tmp_path / "c", tmp_path / "o", tmp_path / "w", 1, 0.0, runner)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("::group::survivors 0") and lines[-1] == "::endgroup::"
    assert lines[-2].startswith("::warning::") and "(exit 5)" in lines[-2]


def test_only_the_shard_and_report_commands_run_under_the_launcher(tmp_path: Path) -> None:
    fake = Fake()
    fake.gate = threading.Barrier(1)
    plan = plan_file(tmp_path, 2)
    pool.run_shards(plan, tmp_path / "o", tmp_path / "w", 2, tmp_path, fake)
    for cmd, _ in fake.calls:
        wrapped = cmd[:2] == [pool.LAUNCHER, "--"]
        assert wrapped == ("--shard" in cmd)  # git and `uv sync` keep the regular network
    assert any(c[:2] == ["uv", "sync"] for c, _ in fake.calls)
    reports = pool.report_command(0, plan, tmp_path / "c.json", tmp_path / "s.json", 1.0)
    assert reports[:2] == [pool.LAUNCHER, "--"] and "--shard-report" in reports


def test_a_wrapped_command_needs_no_network_to_start(tmp_path: Path) -> None:
    shard = pool.shard_command(0, tmp_path / "p.json", tmp_path / "o.json", 2)
    report = pool.report_command(0, tmp_path / "p.json", tmp_path / "c", tmp_path / "s", 1.0)
    for cmd in (shard, report):
        assert "--frozen" in cmd and "--no-sync" in cmd  # no lock update, no sync, no download
        assert "sync" not in cmd
        # mutation.py runs `uv run` itself, after it rewrites pyproject.toml: those calls must
        # not rebuild the package or ask the package index, so the environment says so
        env_part = cmd[cmd.index("env") + 1 : cmd.index("uv")]
        assert {"UV_NO_SYNC=1", "UV_OFFLINE=1"} <= set(env_part)


def test_the_launcher_is_looked_up_on_the_path() -> None:
    assert not pool.launcher_missing(lambda name: "/bin/" + name)
    assert pool.launcher_missing(lambda name: None)
    seen: list[str] = []

    def look(name: str) -> str | None:
        seen.append(name)
        return None

    pool.launcher_missing(look)
    assert seen == [pool.LAUNCHER]


def argv(tmp_path: Path, mode: str) -> list[str]:
    base = ["--plan-file", str(plan_file(tmp_path, 1)), "--out-dir", str(tmp_path / "o")]
    base += ["--work-dir", str(tmp_path / "w"), "--workers", "1"]
    if mode == "reports":
        base += ["--counts-dir", str(tmp_path / "c"), "--job-end", "1.0"]
    return [mode, *base]


def test_a_runner_without_the_launcher_fails_the_shards_before_any_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pool.shutil, "which", lambda name: None)
    called: list[str] = []

    def stub(*a: Any, **k: Any) -> int:
        called.append("shards")
        return 0

    monkeypatch.setattr(pool, "run_shards", stub)
    assert pool.main(argv(tmp_path, "shards")) == 1
    out = capsys.readouterr().out
    assert out.startswith("::error::") and pool.LAUNCHER in out
    assert "ENGSYS_PRIVATE_LOOPBACK" in out and called == []
    assert not (tmp_path / "w").exists()  # nothing was created


def test_a_runner_without_the_launcher_only_warns_for_the_survivor_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(pool.shutil, "which", lambda name: None)
    called: list[str] = []

    def stub(*a: Any, **k: Any) -> int:
        called.append("reports")
        return 0

    monkeypatch.setattr(pool, "run_reports", stub)
    assert pool.main(argv(tmp_path, "reports")) == 0  # report only: never the job's result
    out = capsys.readouterr().out
    assert out.startswith("::warning::") and pool.LAUNCHER in out and called == []


def test_a_start_failure_of_the_launcher_itself_fails_that_shard(tmp_path: Path) -> None:
    def runner(cmd: list[str], cwd: Path, log: Path) -> int:
        if cmd[0] == pool.LAUNCHER:
            raise FileNotFoundError(pool.LAUNCHER)
        return 0

    rc = pool.run_shards(
        plan_file(tmp_path, 2), tmp_path / "o", tmp_path / "w", 2, tmp_path, runner
    )
    assert rc == 1


def test_the_usage_error_of_the_report_mode_comes_before_the_launcher_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool.shutil, "which", lambda name: None)
    assert pool.main(argv(tmp_path, "reports")[:-4]) == 2  # no --counts-dir, no --job-end
