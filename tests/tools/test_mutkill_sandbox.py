"""Tests for the mutkill experiment's sandbox (#335; experiments/mutkill).

The runs in a real sandbox need bwrap and a cgroup the test run has to itself, so they skip without
them.  CI gives them both (tools/ci/in_own_cgroup.sh).  To run them by hand:

    systemd-run --user --scope -p Delegate=yes python -m pytest <this file>
"""

from __future__ import annotations

import contextlib
import functools
import importlib.util
import os
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "experiments" / "mutkill"

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the sandbox is Linux only")


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sandbox = load("mutkill_sandbox", HERE / "sandbox.py")
result = load("mutkill_result", HERE / "result.py")


def test_the_command_shows_only_usr_and_the_mounts() -> None:
    command = sandbox.bwrap_command([(Path("/a"), "/work/tree")], {"CI": "true"}, 1000)
    bound = [command[n + 1 : n + 3] for n, arg in enumerate(command) if arg == "--ro-bind"]
    assert bound == [["/usr", "/usr"], ["/a", "/work/tree"]]
    assert "--bind" not in command and "--share-net" not in command
    assert {"--unshare-all", "--disable-userns", "--clearenv"} <= set(command)
    assert command[command.index("--tmpfs") - 2 :][:4] == [
        "--size",
        "1000",
        "--tmpfs",
        sandbox.SCRATCH,
    ]
    names = [command[n + 1] for n, arg in enumerate(command) if arg == "--setenv"]
    assert names == ["TMPDIR", "CI"]


STDLIB = f"lib/python{sys.version_info.major}.{sys.version_info.minor}"


def test_a_linked_interpreter_is_mounted_under_both_names(tmp_path: Path) -> None:
    (tmp_path / "real" / STDLIB).mkdir(parents=True)
    (tmp_path / "link").symlink_to("real")
    mounts = sandbox.interpreter_mounts([str(tmp_path / "link"), "/usr/local"])
    real = (tmp_path / "real").resolve()
    assert mounts == [
        (real / STDLIB, str(tmp_path / "link" / STDLIB)),
        (real / STDLIB, str(real / STDLIB)),
    ]


def shared_prefix(root: Path) -> Path:
    """A prefix laid out as ``~/.local`` is: an interpreter beside someone's own files."""
    for name in (STDLIB, "bin", "share/keyrings", "lib/other"):
        (root / name).mkdir(parents=True)
    for name in ("pyvenv.cfg", "bin/python3", "bin/python-secrets", "share/keyrings/private",
                 "lib/other/private", "private"):  # fmt: skip
        (root / name).write_text("", encoding="utf-8")
    (root / "bin/python").symlink_to("python3")
    return root.resolve()


def test_only_the_runtime_is_mounted_from_a_shared_prefix(tmp_path: Path) -> None:
    prefix = shared_prefix(tmp_path / "local")
    mounts = sandbox.interpreter_mounts([str(prefix)])
    shown = sorted(str(Path(target).relative_to(prefix)) for _, target in mounts)
    assert shown == ["bin/python", "bin/python3", STDLIB, "pyvenv.cfg"]
    command = sandbox.bwrap_command(mounts, {}, 1000)
    link = command.index(str(prefix / "bin/python"))
    assert command[link - 2 : link] == ["--symlink", "python3"]


def test_a_run_sees_nothing_else_in_a_shared_prefix(cgroups: Any, tmp_path: Path) -> None:
    prefix = shared_prefix(tmp_path / "local")
    private = [prefix / "private", prefix / "share/keyrings/private", prefix / "bin/python-secrets"]
    source = (
        "import os\n"
        f"assert os.path.exists({str(prefix / 'bin/python')!r})\n"
        f"for path in {[str(path) for path in private]!r}:\n"
        "    assert not os.path.exists(path), path\n"
    )
    seen = python(cgroups, source, mounts=sandbox.interpreter_mounts([str(prefix)]))
    assert seen.exit_status == 0, seen.output


def test_a_link_through_another_directory_does_not_mount_it(tmp_path: Path) -> None:
    for name in ("python/bin", "local/bin", "venv/bin"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "python/bin/python").write_text("", encoding="utf-8")
    (tmp_path / "venv/pyvenv.cfg").write_text("", encoding="utf-8")
    (tmp_path / "local/bin/python").symlink_to(tmp_path / "python/bin/python")
    (tmp_path / "venv/bin/python").symlink_to(tmp_path / "local/bin/python")
    prefixes = [str(tmp_path / "venv"), str(tmp_path / "python")]
    mounts = sandbox.interpreter_mounts(prefixes, str(tmp_path / "venv/bin/python"))
    shown = [str(Path(target).relative_to(tmp_path.resolve())) for _, target in mounts]
    assert shown == ["python/bin/python", "venv/bin/python", "venv/pyvenv.cfg"]


def test_a_prefix_that_holds_the_home_directory_is_refused() -> None:
    with pytest.raises(sandbox.SandboxError):
        sandbox.interpreter_mounts([str(Path.home().parent)])


@pytest.mark.parametrize(
    ("oom", "oom_kill", "pids", "seen"),
    [
        (0, 0, 0, (False, False)),
        (1, 1, 0, (True, False)),
        (0, 0, 1, (True, False)),
        (0, 2, 0, (False, True)),
    ],
    ids=["nothing", "own memory", "own processes", "killed from outside"],
)
def test_whose_limit_was_hit(
    tmp_path: Path, oom: int, oom_kill: int, pids: int, seen: tuple[bool, bool]
) -> None:
    events = f"oom {oom}\noom_kill {oom_kill}\n"
    (tmp_path / "memory.events").write_text(events, encoding="utf-8")
    (tmp_path / "pids.events").write_text(f"max {pids}\n", encoding="utf-8")
    assert sandbox._limits(tmp_path) == seen


def test_a_cgroup_that_cannot_be_divided_is_refused(tmp_path: Path) -> None:
    with pytest.raises(sandbox.SandboxError):
        sandbox.Cgroups(tmp_path / "absent")


def test_the_root_cgroup_is_refused(tmp_path: Path) -> None:
    (tmp_path / "cgroup").write_text("0::/\n", encoding="utf-8")
    with pytest.raises(sandbox.SandboxError, match="root cgroup"):  # quality-ok: which check #335
        sandbox._own_cgroup(tmp_path / "cgroup")


def test_a_cgroup_with_other_processes_is_refused_untouched(tmp_path: Path) -> None:
    (tmp_path / "cgroup.procs").write_text(f"1\n{os.getpid()}\n", encoding="utf-8")
    with pytest.raises(sandbox.SandboxError, match="alone"):  # quality-ok: which check #335
        sandbox.Cgroups(tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == ["cgroup.procs"]


def test_a_run_that_outlives_its_kill_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stuck:
        def poll(self) -> None:
            return None

    monkeypatch.setattr(sandbox, "GRACE", 0.2)
    read, write = os.pipe()
    try:
        with pytest.raises(TimeoutError):
            sandbox._watch(Stuck(), tmp_path, {read: bytearray()}, read, 0.1)
    finally:
        os.close(read)
        os.close(write)


def test_a_machine_with_no_known_keyctl_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox, "KEY_CALLS", {})
    with pytest.raises(sandbox.SandboxError, match="key calls"):  # quality-ok: which check #335
        sandbox._keyctl()


def test_a_run_that_lost_messages_is_not_read() -> None:
    sent = (
        b'{"seq": 0, "event": "start"}\n{"seq": 1, "event": "collected", "nodeids": []}\n'
        b'{"seq": 2, "event": "bindings", "intact": true, "loaded": true}\n'
        b'{"seq": 3, "event": "finish", "exitstatus": 5}\n'
    )
    assert result.classify(result.Observed(5), sent).kind == "no_tests"
    assert result.classify(result.Observed(5, lost=True), sent).kind == "unobserved"


def move_bystanders(root: Path) -> None:
    """Move this run's other processes out of its cgroup: a supervisor must be alone in its own."""
    aside = root / f"bystanders-{os.getpid()}"
    aside.mkdir()
    for pid in (root / "cgroup.procs").read_text().split():
        if int(pid) != os.getpid():
            with contextlib.suppress(ProcessLookupError):  # it ended in the meantime
                (aside / "cgroup.procs").write_text(pid)


@pytest.fixture(scope="module")
def cgroups() -> Any:
    # Set by tools/ci/in_own_cgroup.sh.  There the cgroup is this run's to rearrange, and a
    # sandbox that cannot be built is a failure, not a skip.
    if os.environ.get("MUTKILL_CI_CGROUP"):
        move_bystanders(sandbox._own_cgroup())
        return sandbox.Cgroups()
    if not shutil.which("bwrap"):
        pytest.skip("no bwrap")
    try:
        return sandbox.Cgroups()
    except sandbox.SandboxError as error:
        pytest.skip(str(error))


def python(cgroups: Any, source: str, mounts: Any = (), **limits: Any) -> Any:
    return sandbox.run(
        cgroups,
        [sys.executable, "-c", source],
        mounts=[*sandbox.interpreter_mounts(), *mounts],
        env={"CI": "true"},
        limits=sandbox.Limits(**{"seconds": 30, **limits}),
    )


SEND = "import os; os.write(int(os.environ['MUTKILL_PIPE_FD']), b'sent\\n')"


def test_a_run_reports_its_status_messages_and_output(cgroups: Any) -> None:
    seen = python(cgroups, f"{SEND}; print('said'); raise SystemExit(3)")
    assert (seen.exit_status, seen.sent) == (3, b"sent\n")
    assert seen.output == b"said\n"
    assert not (seen.infra or seen.timed_out or seen.hit_limit)


def test_a_run_sees_no_secret_no_home_and_no_network(cgroups: Any, tmp_path: Path) -> None:
    (tmp_path / "state").write_text("result", encoding="utf-8")
    source = (
        "import os, socket\n"
        f"assert not os.path.exists({str(tmp_path / 'state')!r})\n"
        f"assert not os.path.exists({str(Path.home() / '.ssh')!r})\n"
        "assert set(os.environ) <= {'CI', 'TMPDIR', 'MUTKILL_PIPE_FD', 'PWD', 'LC_CTYPE'}\n"
        "assert [name for _, name in socket.if_nameindex()] == ['lo']\n"
        "assert len([p for p in os.listdir('/proc') if p.isdigit()]) <= 2\n"
    )
    seen = python(cgroups, source)
    assert seen.exit_status == 0, seen.output


def test_no_process_in_the_sandbox_shows_the_harness_environment(
    cgroups: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_SECRET", "not-for-the-test")
    source = (
        "import glob\n"
        "paths = glob.glob('/proc/[0-9]*/environ')\n"
        "assert '/proc/1/environ' in paths\n"
        "for path in paths:\n"
        "    assert b'HARNESS_SECRET' not in open(path, 'rb').read(), path\n"
    )
    seen = python(cgroups, source)
    assert seen.exit_status == 0, seen.output


def test_a_harness_without_bwrap_runs_nothing(
    cgroups: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(sandbox.SandboxError):
        python(cgroups, "pass")


def test_only_the_scratch_directory_can_be_written(cgroups: Any, tmp_path: Path) -> None:
    source = (
        "import os\n"
        "open('mine', 'w').close()\n"
        "for path in ('/x', '/work/x', '/work/tree/x', '/dev/shm/x', '/usr/x'):\n"
        "    try:\n"
        "        open(path, 'w')\n"
        "    except OSError:\n"
        "        continue\n"
        "    raise SystemExit(path)\n"
    )
    seen = python(cgroups, source, mounts=[(tmp_path, "/work/tree")])
    assert seen.exit_status == 0, seen.output
    assert not list(tmp_path.iterdir())


def test_the_time_limit_ends_the_run_and_its_children(cgroups: Any) -> None:
    source = f"{SEND}\nimport os, time\nos.fork()\ntime.sleep(60)"
    seen = python(cgroups, source, seconds=2)
    assert seen.timed_out and not seen.infra and seen.sent.startswith(b"sent\n")


def test_a_run_that_closes_its_pipes_still_meets_the_time_limit(cgroups: Any) -> None:
    source = "import os, time\nos.closerange(1, 1024)\ntime.sleep(60)"
    assert python(cgroups, source, seconds=2).timed_out


@pytest.mark.parametrize(
    ("source", "limits"),
    [
        ("x = bytearray(512 * 1024 * 1024)", {"memory": 128 * 1024 * 1024}),
        (
            "import threading, time\n"
            "for _ in range(50):\n"
            "    threading.Thread(target=time.sleep, args=(1,)).start()",
            {"processes": 10},
        ),
    ],
    ids=["memory", "processes"],
)
def test_a_limit_that_is_hit_is_seen(cgroups: Any, source: str, limits: Any) -> None:
    seen = python(cgroups, source, **limits)
    assert seen.hit_limit and not seen.infra
    assert result.classify(observed(seen), seen.sent).kind == "crash"


def test_a_sandbox_that_does_not_start_is_infra(cgroups: Any, tmp_path: Path) -> None:
    seen = python(cgroups, "pass", mounts=[(tmp_path / "absent", "/work/tree")])
    assert seen.infra


def test_a_command_that_cannot_be_started_is_infra(cgroups: Any) -> None:
    seen = sandbox.run(
        cgroups,
        ["/work/absent"],
        mounts=sandbox.interpreter_mounts(),
        env={},
        limits=sandbox.Limits(seconds=30),
    )
    assert seen.infra, seen.output


def test_messages_past_the_limit_are_marked_lost(
    cgroups: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not python(cgroups, SEND).lost
    monkeypatch.setattr(sandbox, "SENT_LIMIT", 4)
    assert python(cgroups, SEND).lost


def test_a_run_can_use_no_kernel_key(cgroups: Any) -> None:
    _, add_key, request_key, keyctl = sandbox._key_calls()
    # Linking the user's keyring (-4) into the run's session (-3) is how its keys would be read.
    calls = [
        (keyctl, 8, -4, -3),
        (keyctl, 0, -3, 0),
        (add_key, b"user", b"x", b"y", 1, -3),
        (request_key, b"user", b"x", 0, 0),
        (keyctl | 0x40000000, 0, -3, 0),
    ]
    source = (
        "import ctypes\n"
        "c = ctypes.CDLL(None, use_errno=True)\n"
        f"for call in {calls!r}:\n"
        "    ctypes.set_errno(0)\n"
        "    assert (c.syscall(*call), ctypes.get_errno()) == (-1, 1), call\n"
        # The sandbox's first process is filtered too, so it cannot be made to call for the run.
        "assert 'Seccomp:\\t2' in open('/proc/1/status').read()\n"
    )
    seen = python(cgroups, source)
    assert seen.exit_status == 0, seen.output


def observed(seen: Any) -> Any:
    return result.Observed(seen.exit_status, seen.infra, seen.timed_out, seen.hit_limit, seen.lost)


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("def test_a():\n    pass\n", "passed"),
        ("def test_a():\n    assert False\n", "failed"),
        ("import os\n\ndef test_a():\n    os.kill(os.getpid(), 9)\n", "crash"),
    ],
    ids=["passes", "fails", "kills itself"],
)
def test_pytest_under_the_recorder(cgroups: Any, tmp_path: Path, source: str, kind: str) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_new.py").write_text(source, encoding="utf-8")
    (tmp_path / "under_test.py").write_text("UNDER_TEST = 1\n", encoding="utf-8")
    # A run counts only if the module under test was imported while watched.
    (tmp_path / "conftest.py").write_text("import under_test\n", encoding="utf-8")
    command = [sys.executable, "-m", "pytest", "-p", "recorder", "-p", "no:cacheprovider"]
    seen = sandbox.run(
        cgroups,
        [*command, "--rootdir=/work/tree", "-c", "/work/tree/pytest.ini", "/work/tree/test_new.py"],
        mounts=[
            *sandbox.interpreter_mounts(),
            (tmp_path, "/work/tree"),
            (HERE / "recorder.py", "/work/harness/recorder.py"),
            (HERE / "bindings.py", "/work/harness/bindings.py"),
        ],
        env={
            "CI": "true",
            "PYTHONPATH": "/work/harness",
            "PYTHONDONTWRITEBYTECODE": "1",
            "MUTKILL_MODULE": "/work/tree/under_test.py",
        },
        limits=sandbox.Limits(seconds=60),
    )
    assert result.classify(observed(seen), seen.sent).kind == kind, seen.output


@pytest.mark.parametrize(("expected", "kind"), [(2, "kill"), (None, "no_kill")])
def test_a_generated_file_is_judged_in_the_real_sandbox(
    cgroups: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected: int | None, kind: str
) -> None:
    monkeypatch.syspath_prepend(str(HERE))  # the judge imports its neighbours by name
    judge = load("mutkill_judge_real", HERE / "judge.py")
    quality = load("mutkill_sandbox_quality", ROOT / "tools" / "ci" / "test_quality.py")
    source = "def add(a: int) -> int:\n    return a + 1\n"
    files = {
        "node/seriatim_node/__init__.py": "",
        "node/seriatim_node/host.py": source,
        "tests/node/conftest.py": "",
        "pyproject.toml": "[tool.mypy]\nstrict = true\n\n[tool.pytest.ini_options]\n",
        "uv.lock": f'[[package]]\nname = "mypy"\nversion = "{version("mypy")}"\n',
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "tree"]):
        subprocess.run([*git, *args], env=env, check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], env=env, check=True, capture_output=True)
    diff = "--- a\n+++ b\n@@ -2,1 +2,1 @@\n-    return a + 1\n+    return a - 1\n"
    check = "host.add(1) == 2" if expected else "isinstance(host.add(1), int)"
    verdict = judge.judge(
        f"from seriatim_node import host\n\n\ndef test_add() -> None:\n    assert {check}\n",
        judge.sample.Mutant("seriatim_node.host.x_add__mutmut_1", diff),
        root=tmp_path,
        commit=head.stdout.decode("ascii").strip(),
        seconds=60,
        quality_scan=quality.scan,
        run=functools.partial(sandbox.run, cgroups),
    )
    assert verdict.kind == kind, verdict
