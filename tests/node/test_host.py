"""`host.py` (TD-slice-4b §2.4), no probe involved: the real host on each OS (CP4), the
service lookups over a fake `psutil`, fake `/proc` and `/sys/fs/cgroup` roots and a recording
`run`, for every platform on any OS (CP7), and `api_ps` against a socket server on loopback
(CP8)."""

from __future__ import annotations

import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import psutil
import pytest
from harness import LOOPBACK, TIMING_BOUND_S, WAIT_S, RawUpstream

from seriatim_node import host as host_module
from seriatim_node.capacity import KILL_WAIT_S, Found, Ran, SysctlFailed, SysctlMissing, Tree
from seriatim_node.host import (
    CGROUP_V1,
    CHUNK,
    NO_ANSWER,
    NOT_FOUND,
    NOT_STARTED,
    NOT_SUPPORTED,
    OUTPUT_CAP,
    PS_BODY_CAP,
    UNREADABLE,
    RealHost,
)
from seriatim_node.status import OLLAMA_UNREACHABLE, PS_TOO_LARGE, PS_UNREADABLE

PY = sys.executable
SLEEP = [PY, "-c", "import time; time.sleep(30)"]


def real(**kw: Any) -> RealHost:
    return RealHost(f"http://{LOOPBACK}:9", **kw)


class Spy:
    """`subprocess.Popen`, keeping each process it starts."""

    def __init__(self) -> None:
        self.started: list[subprocess.Popen[bytes]] = []

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(argv, **kw)  # noqa: S603 - the test's own commands
        self.started.append(proc)
        return proc


def gone(pid: int) -> bool:
    """Whether `pid` has ended, waiting up to WAIT_S for it (a zombie counts as ended)."""
    end = time.monotonic() + WAIT_S
    while time.monotonic() < end:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.02)
    return False


# --- CP4: which -----------------------------------------------------------------------------------


@pytest.mark.td("CP4")
def test_which_finds_the_tests_python_as_an_absolute_path():
    exe = Path(PY)
    name = exe.stem if sys.platform == "win32" else exe.name
    found = real(environ={"PATH": str(exe.parent), "PATHEXT": ".COM;.EXE"}).which(name)
    assert found is not None
    assert os.path.isabs(found)
    assert Path(found).resolve() == exe.resolve()


@pytest.mark.td("CP4")
def test_which_never_searches_the_current_directory(tmp_path: Path, monkeypatch):
    tool = tmp_path / ("only-here.exe" if sys.platform == "win32" else "only-here")
    tool.write_bytes(b"#!/bin/sh\n")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.chdir(tmp_path)
    sep = ";" if sys.platform == "win32" else ":"
    host = real(environ={"PATH": sep.join(["", ".", "relative"]), "PATHEXT": ".EXE"})
    assert host.which("only-here") is None
    assert real(environ={}).which("only-here") is None
    assert real(environ={"PATH": str(tmp_path), "PATHEXT": ".EXE"}).which("only-here") == str(tool)


def test_which_skips_a_file_that_is_not_executable_on_posix(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.write_bytes(b"")
    plain.chmod(0o644)
    host = real(environ={"PATH": str(tmp_path)}, platform="linux")
    assert host.which("plain") is None or sys.platform == "win32"
    assert host.which("missing") is None


def test_which_tries_each_pathext_extension_lower_cased(tmp_path: Path):
    (tmp_path / "tool.cmd").write_bytes(b"")
    (tmp_path / "tool.cmd").chmod(0o755)
    host = real(environ={"PATH": f"{tmp_path};", "PATHEXT": ".EXE;;.CMD"}, platform="win32")
    assert host.which("tool") == os.path.join(str(tmp_path), "tool.cmd")
    host = real(environ={"PATH": str(tmp_path)}, platform="win32")  # PATHEXT's default
    assert host.which("tool") == os.path.join(str(tmp_path), "tool.cmd")


# --- CP4: run -------------------------------------------------------------------------------------


@pytest.mark.td("CP4")
def test_run_returns_the_exit_code_and_the_output():
    host = real()
    script = "import sys; sys.stdout.buffer.write(b'caf\\xc3\\xa9 \\xff\\n'); sys.exit(3)"
    assert host.run([PY, "-c", script], 10) == Ran(3, "café \ufffd\n")
    assert host.run([PY, "-c", "pass"], 10) == Ran(0, "")


@pytest.mark.td("CP4")
def test_run_closes_stdin_and_drops_stderr():
    script = "import sys; sys.stderr.write('secret'); print(repr(sys.stdin.read()), end='')"
    assert real().run([PY, "-c", script], 10) == Ran(0, "''")


@pytest.mark.td("CP4")
def test_a_command_past_its_timeout_is_killed():
    spy = Spy()
    host = real(popen=spy)
    t0 = time.perf_counter()
    assert host.run(SLEEP, 0.5) == Ran(None, "")
    assert time.perf_counter() - t0 < 0.5 + KILL_WAIT_S + TIMING_BOUND_S
    (proc,) = spy.started
    assert gone(proc.pid)


@pytest.mark.td("CP4")
def test_a_grandchild_holding_the_pipe_dies_with_the_child(tmp_path: Path):
    record = tmp_path / "grandchild.pid"
    grandchild = (
        f"import os, time; open({str(record)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    )
    child = (  # starts the grandchild, waits for its PID, and exits
        "import os, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        f"while not os.path.exists({str(record)!r}): time.sleep(0.02)\n"
    )
    spy = Spy()
    t0 = time.perf_counter()
    assert real(popen=spy).run([PY, "-c", child], 3) == Ran(None, "")
    assert time.perf_counter() - t0 < 3 + KILL_WAIT_S + TIMING_BOUND_S
    assert gone(spy.started[0].pid)
    assert gone(int(record.read_text()))


@pytest.mark.td("CP4")
def test_output_past_the_cap_is_an_overflow_and_never_held_whole(monkeypatch):
    held: list[Any] = []
    original = host_module._Output

    class Keep(original):  # type: ignore[misc, valid-type]
        def __init__(self, proc: Any) -> None:
            super().__init__(proc)
            held.append(self)

    monkeypatch.setattr(host_module, "_Output", Keep)
    script = f"import sys; sys.stdout.buffer.write(b'x' * {2 * OUTPUT_CAP}); sys.stdout.flush()"
    t0 = time.perf_counter()
    r = real().run([PY, "-c", script], 10)
    assert r.overflow and r.stdout == "" and not r.refused
    assert time.perf_counter() - t0 < 10
    assert OUTPUT_CAP < len(held[0].buf) <= OUTPUT_CAP + CHUNK


@pytest.mark.td("CP4")
def test_while_an_abandoned_child_lives_run_starts_nothing(monkeypatch):
    spy = Spy()
    host = real(popen=spy)
    monkeypatch.setattr(host, "_kill", lambda proc, job: None)  # the kill reaches nothing
    try:
        t0 = time.perf_counter()
        assert host.run(SLEEP, 0.2) == Ran(None, "")
        assert time.perf_counter() - t0 < 0.2 + KILL_WAIT_S + TIMING_BOUND_S
        (abandoned,) = spy.started
        assert abandoned.poll() is None  # alive: abandoned with its reader
        t0 = time.perf_counter()
        assert host.run([PY, "-c", "pass"], 10) == Ran(None, "", refused=True)
        assert time.perf_counter() - t0 < TIMING_BOUND_S
        assert len(spy.started) == 1  # nothing started
    finally:
        spy.started[0].kill()
        spy.started[0].wait(WAIT_S)
    assert host._abandoned is not None and host._abandoned[2].done.wait(WAIT_S)  # its reader
    assert host.run([PY, "-c", "print('ok', end='')"], 10) == Ran(0, "ok")
    assert len(spy.started) == 2
    assert host._abandoned is None and spy.started[0].stdout.closed  # dropped, and closed


@pytest.mark.td("CP4")
@pytest.mark.skipif(sys.platform == "win32", reason="the job object holds every descendant")
def test_a_grandchild_that_left_the_group_holding_the_pipe_is_one_stuck_reader(tmp_path: Path):
    record = tmp_path / "grandchild.pid"
    grandchild = (
        f"import os, time; open({str(record)!r}, 'w').write(str(os.getpid())); time.sleep(30)"
    )
    child = (  # a grandchild in a session of its own, holding stdout; the child exits
        "import os, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], start_new_session=True)\n"
        f"while not os.path.exists({str(record)!r}): time.sleep(0.02)\n"
    )
    spy = Spy()
    host = real(popen=spy)
    try:
        assert host.run([PY, "-c", child], 2) == Ran(None, "")
        assert host.run([PY, "-c", child], 2) == Ran(None, "", refused=True)
        assert len(spy.started) == 1  # the child reaped, but its reader still lives
    finally:
        if record.exists():
            os.kill(int(record.read_text()), signal.SIGKILL)
    assert host._abandoned is not None and host._abandoned[2].done.wait(WAIT_S)
    assert host.run([PY, "-c", "pass"], 10) == Ran(0, "")


@pytest.mark.td("CP4")
def test_a_run_while_another_is_in_flight_is_refused():
    spy = Spy()
    host = real(popen=spy)
    first: list[Ran] = []
    slow = [PY, "-c", "import time; time.sleep(1)"]
    t = threading.Thread(target=lambda: first.append(host.run(slow, 10)))
    t.start()
    end = time.monotonic() + WAIT_S
    while not spy.started and time.monotonic() < end:
        time.sleep(0.01)
    assert host.run([PY, "-c", "pass"], 10) == Ran(None, "", refused=True)
    t.join(WAIT_S)
    assert first == [Ran(0, "")] and len(spy.started) == 1


@pytest.mark.td("CP4")
def test_a_command_that_cant_be_started_is_a_failed_run_not_a_raise(tmp_path: Path):
    assert real().run([str(tmp_path / "removed-since-which")], 5) == Ran(NOT_STARTED, "")
    assert NOT_STARTED == 127


@pytest.mark.td("CP4")
def test_metal_and_sysctl_on_this_runner():
    host = real()
    metal = host.metal()
    print(f"metal on {sys.platform}: {metal}")  # on record in the job's log
    if sys.platform == "darwin":
        memsize = host.sysctl("hw.memsize")
        assert isinstance(memsize, int) and memsize > 0
        assert host.sysctl("seriatim.no.such.oid") == SysctlMissing()
    else:
        assert metal is None
        assert host.sysctl("hw.memsize") == SysctlFailed()


def test_metal_is_none_when_any_call_raises(monkeypatch):
    def broken(name: str) -> Any:
        raise RuntimeError("no Metal")

    monkeypatch.setattr(host_module.importlib, "import_module", broken)
    assert real().metal() is None


def test_metal_reads_the_default_device(monkeypatch):
    class Device:
        def hasUnifiedMemory(self) -> int:  # noqa: N802 - PyObjC's names
            return 1

        def recommendedMaxWorkingSetSize(self) -> float:  # noqa: N802
            return 7.0

    binding = ModuleType("Metal")
    devices = iter([Device(), None])
    binding.MTLCreateSystemDefaultDevice = lambda: next(devices)  # type: ignore[attr-defined]
    monkeypatch.setattr(host_module.importlib, "import_module", lambda name: binding)
    assert real().metal() == host_module.Metal(True, 7)
    assert real().metal() is None


# --- CP7: fakes -----------------------------------------------------------------------------------


class NoSuchProcess(Exception):
    pass


class AccessDenied(Exception):
    pass


class Proc:
    def __init__(self, pid: int, name: Any = "x", parents: Any = (), children: Any = ()) -> None:
        self.pid, self._name, self._parents, self._children = pid, name, parents, children

    def _answer(self, value: Any) -> Any:
        if isinstance(value, type) and issubclass(value, Exception):
            raise value()
        return value

    def name(self) -> str:
        return self._answer(self._name)

    def parents(self) -> list[Proc]:
        return [Proc(p) for p in self._answer(self._parents)]

    def children(self, recursive: bool = False) -> list[Proc]:
        assert recursive
        return [Proc(p) for p in self._answer(self._children)]


class Service:
    def __init__(self, name: str, pid: Any) -> None:
        self._name, self._pid = name, pid

    def name(self) -> str:
        return self._name

    def pid(self) -> int | None:
        if isinstance(self._pid, type):
            raise self._pid()
        return self._pid


def fake_psutil(procs: Sequence[Proc] = (), services: Sequence[Service] = ()) -> ModuleType:
    m = ModuleType("psutil")
    table = {p.pid: p for p in procs}
    by_name = {s.name(): s for s in services}

    def process(pid: int) -> Proc:
        if pid not in table:
            raise NoSuchProcess()
        return table[pid]

    def service_get(name: str) -> Service:
        if name not in by_name:
            raise NoSuchProcess()
        return by_name[name]

    m.NoSuchProcess = NoSuchProcess  # type: ignore[attr-defined]
    m.AccessDenied = AccessDenied  # type: ignore[attr-defined]
    m.Process = process  # type: ignore[attr-defined]
    m.process_iter = lambda: list(procs)  # type: ignore[attr-defined]
    m.win_service_get = service_get  # type: ignore[attr-defined]
    m.win_service_iter = lambda: list(services)  # type: ignore[attr-defined]
    return m


class Untouchable(ModuleType):
    def __getattribute__(self, name: str) -> Any:
        raise AssertionError(f"psutil.{name} was called")


class Runs:
    """`run`, recorded, answering from a script."""

    def __init__(self, *answers: Ran) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, argv: Sequence[str], timeout_s: float) -> Ran:
        self.calls.append((list(argv), timeout_s))
        return self.answers.pop(0)


def linux_host(
    tmp_path: Path, psutil_module: ModuleType, runs: Runs, *, systemctl: bool = True
) -> RealHost:
    host = RealHost(
        f"http://{LOOPBACK}:9",
        psutil_module=psutil_module,
        proc_root=tmp_path / "proc",
        cgroup_root=tmp_path / "cgroup",
        platform="linux",
    )
    host.run = runs  # type: ignore[method-assign]
    host.which = lambda name: "/placeholder/systemctl" if systemctl else None  # type: ignore[method-assign]
    return host


def entry(hierarchy: int, controllers: str, path: str) -> str:
    """One line of /proc/<pid>/cgroup: `hierarchy-ID:controllers:path`."""
    return f"{hierarchy}:{controllers}:{path}\n"


def unified(path: str) -> str:
    """The unified hierarchy's line: ID 0, no controllers."""
    return entry(0, "", path)


def cgroup_line(tmp_path: Path, pid: int, text: str) -> None:
    d = tmp_path / "proc" / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cgroup").write_text(text, encoding="utf-8")


def cgroup_procs(tmp_path: Path, path: str, pids: Sequence[int | str]) -> None:
    d = tmp_path / "cgroup" / path.lstrip("/")
    d.mkdir(parents=True, exist_ok=True)
    (d / "cgroup.procs").write_text("".join(f"{p}\n" for p in pids), encoding="utf-8")


UNIT = "/system.slice/ollama.service"


def windows_host(psutil_module: ModuleType) -> RealHost:
    host = RealHost(f"http://{LOOPBACK}:9", psutil_module=psutil_module, platform="win32")

    def no_run(argv: Sequence[str], timeout_s: float) -> Ran:
        raise AssertionError("no command on Windows")

    host.run = no_run  # type: ignore[method-assign]
    return host


# --- CP7: service_tree ----------------------------------------------------------------------------


@pytest.mark.td("CP7")
def test_windows_the_service_found():
    ps = fake_psutil([Proc(100, children=[101, 102])], [Service("seriatim-ollama", 100)])
    tree = windows_host(ps).service_tree("seriatim-ollama", 5)
    assert tree == Tree(frozenset({100, 101, 102}), None)


@pytest.mark.td("CP7")
@pytest.mark.parametrize("pid", [0, None])
def test_windows_a_stopped_service_is_not_found(pid):
    ps = fake_psutil([], [Service("seriatim-ollama", pid)])
    assert windows_host(ps).service_tree("seriatim-ollama", 5) == Tree(frozenset(), NOT_FOUND)


@pytest.mark.td("CP7")
def test_windows_a_missing_service_is_not_found():
    ps = fake_psutil([], [Service("other", 100)])
    assert windows_host(ps).service_tree("seriatim-ollama", 5) == Tree(frozenset(), NOT_FOUND)


def test_windows_a_service_whose_pid_is_refused_is_unreadable():
    ps = fake_psutil([], [Service("seriatim-ollama", AccessDenied)])
    assert windows_host(ps).service_tree("seriatim-ollama", 5) == Tree(frozenset(), UNREADABLE)


@pytest.mark.td("CP7")
def test_linux_systemctl_gets_the_unit_after_dashes_and_the_smaller_timeout(tmp_path: Path):
    cgroup_line(tmp_path, 100, entry(1, "name=systemd", UNIT) + unified(UNIT))
    cgroup_procs(tmp_path, UNIT, [100, 101, 300])
    ps = fake_psutil([Proc(100, children=[101])])
    runs = Runs(Ran(0, "100\n"), Ran(0, "100\n"))
    host = linux_host(tmp_path, ps, runs)
    assert host.service_tree("-unit", 5) == Tree(frozenset({100, 101, 300}), None)
    assert host.service_tree("ollama.service", 0.7).pids == {100, 101, 300}
    argv = ["/placeholder/systemctl", "show", "--property=MainPID", "--value", "--"]
    assert runs.calls == [(argv + ["-unit"], 2.0), (argv + ["ollama.service"], 0.7)]


@pytest.mark.td("CP7")
@pytest.mark.parametrize(
    ("ran", "error"),
    [
        (Ran(0, "0\n"), NOT_FOUND),
        (Ran(1, "100\n"), NOT_FOUND),
        (Ran(0, "\n"), NOT_FOUND),
        (Ran(0, "x\n"), NOT_FOUND),
        (Ran(0, "１\n"), NOT_FOUND),  # a full-width digit
        (Ran(None, ""), NO_ANSWER),
        (Ran(None, "", refused=True), NO_ANSWER),
    ],
)
def test_linux_systemctls_answers(tmp_path: Path, ran, error):
    host = linux_host(tmp_path, Untouchable("psutil"), Runs(ran))
    assert host.service_tree("ollama.service", 5) == Tree(frozenset(), error)


def test_linux_without_systemctl_the_service_is_not_found(tmp_path: Path):
    host = linux_host(tmp_path, Untouchable("psutil"), Runs(), systemctl=False)
    assert host.service_tree("ollama.service", 5) == Tree(frozenset(), NOT_FOUND)


@pytest.mark.td("CP7")
def test_linux_the_cgroup_adds_a_re_parented_runner(tmp_path: Path):
    cgroup_line(tmp_path, 100, unified(UNIT))
    cgroup_procs(tmp_path, UNIT, [100, 555])  # 555 is no child of 100 any more
    ps = fake_psutil([Proc(100, children=[101])])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset({100, 101, 555}), None)


@pytest.mark.td("CP7")
def test_linux_on_cgroup_v1_the_tree_comes_without_the_cgroup(tmp_path: Path):
    cgroup_line(tmp_path, 100, "12:pids:/system.slice/ollama.service\n1:name=systemd:/x\n")
    ps = fake_psutil([Proc(100, children=[101])])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset({100, 101}), None, (CGROUP_V1,))


def test_linux_an_unreadable_cgroup_makes_the_tree_unreadable(tmp_path: Path):
    ps = fake_psutil([Proc(100, children=[101])])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset(), UNREADABLE)  # no /proc/100/cgroup
    cgroup_line(tmp_path, 100, unified(UNIT))  # and no cgroup.procs
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset(), UNREADABLE)


@pytest.mark.td("CP7")
def test_a_process_gone_during_the_walk_is_skipped(tmp_path: Path):
    cgroup_line(tmp_path, 100, unified(UNIT))
    cgroup_procs(tmp_path, UNIT, [100, 101])
    ps = fake_psutil([Proc(100, children=NoSuchProcess)])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset({100, 101}), None)
    # The main process itself gone: its PID stays, with nothing under it.
    tree = windows_host(fake_psutil([], [Service("s", 100)])).service_tree("s", 5)
    assert tree == Tree(frozenset({100}), None)


@pytest.mark.td("CP7")
def test_access_denied_on_a_descendant_makes_the_tree_unreadable(tmp_path: Path):
    cgroup_line(tmp_path, 100, unified(UNIT))
    cgroup_procs(tmp_path, UNIT, [100])
    ps = fake_psutil([Proc(100, children=AccessDenied)])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset(), UNREADABLE)
    ps = fake_psutil([Proc(100, children=AccessDenied)], [Service("s", 100)])
    assert windows_host(ps).service_tree("s", 5) == Tree(frozenset(), UNREADABLE)


@pytest.mark.td("CP7")
def test_darwin_has_no_service_lookup(tmp_path: Path):
    host = RealHost(f"http://{LOOPBACK}:9", psutil_module=Untouchable("psutil"), platform="darwin")
    assert host.service_tree("org.seriatim.ollama", 5) == Tree(frozenset(), NOT_SUPPORTED)


# --- CP7: find_ollama_service ---------------------------------------------------------------------


@pytest.mark.td("CP7")
def test_windows_the_default_running():
    ps = fake_psutil([], [Service("seriatim-ollama", 100)])
    assert windows_host(ps).find_ollama_service("seriatim-ollama") == Found(
        "seriatim-ollama", "default"
    )


@pytest.mark.td("CP7")
@pytest.mark.parametrize("default", [[], [Service("seriatim-ollama", 0)]])
def test_windows_a_wrapper_whose_tree_holds_ollama_is_the_only_match(default):
    procs = [Proc(60, "ollama.exe", parents=[50, 4]), Proc(70, "game.exe", parents=[40])]
    services = [*default, Service("wrapped", 50), Service("other", 40), Service("idle", 0)]
    host = windows_host(fake_psutil(procs, services))
    assert host.find_ollama_service("seriatim-ollama") == Found("wrapped", "only match")


@pytest.mark.td("CP7")
def test_windows_a_service_whose_own_pid_is_ollama_matches():
    procs = [Proc(60, "C:\\Program Files\\Ollama\\Ollama.EXE", parents=[4])]
    host = windows_host(fake_psutil(procs, [Service("direct", 60)]))
    assert host.find_ollama_service("seriatim-ollama") == Found("direct", "only match")


@pytest.mark.td("CP7")
def test_windows_a_service_whose_pid_is_refused_is_skipped():
    procs = [Proc(60, "ollama.exe", parents=[50])]
    services = [Service("restricted", AccessDenied), Service("gone", NoSuchProcess)]
    host = windows_host(fake_psutil(procs, [*services, Service("wrapped", 50)]))
    assert host.find_ollama_service("seriatim-ollama") == Found("wrapped", "only match")


@pytest.mark.td("CP7")
def test_windows_no_match_and_several_match():
    procs = [
        Proc(60, "ollama.exe", parents=[50]),
        Proc(61, "ollama_llama_server.exe", parents=[51]),
    ]
    host = windows_host(fake_psutil(procs[:1], [Service("unrelated", 70)]))
    assert host.find_ollama_service("seriatim-ollama") == Found(None, "no match")
    host = windows_host(fake_psutil(procs, [Service("a", 50), Service("b", 51)]))
    assert host.find_ollama_service("seriatim-ollama") == Found(None, "several match")


@pytest.mark.td("CP7")
def test_windows_a_process_unreadable_while_its_parents_are_read_is_skipped():
    procs = [
        Proc(60, NoSuchProcess),
        Proc(61, AccessDenied),
        Proc(62, "ollama.exe", parents=NoSuchProcess),
        Proc(63, "ollama.exe", parents=AccessDenied),
        Proc(64, "ollama.exe", parents=[50]),
    ]
    services = [Service("a", 60), Service("b", 61), Service("c", 62), Service("d", 63)]
    host = windows_host(fake_psutil(procs, [*services, Service("wrapped", 50)]))
    assert host.find_ollama_service("seriatim-ollama") == Found("wrapped", "only match")


@pytest.mark.td("CP7")
def test_windows_a_pid_hosting_several_services_matches_none_of_them():
    # Task Scheduler's: ollama.exe under taskhostw (70) under a svchost (80) hosting several.
    procs = [Proc(60, "ollama.exe", parents=[70, 80, 4])]
    shared = [Service("Schedule", 80), Service("BITS", 80), Service("Themes", 80)]
    host = windows_host(fake_psutil(procs, shared))
    assert host.find_ollama_service("seriatim-ollama") == Found(None, "no match")
    host = windows_host(fake_psutil(procs, [*shared, Service("wrapped", 70)]))
    assert host.find_ollama_service("seriatim-ollama") == Found("wrapped", "only match")


@pytest.mark.td("CP7")
def test_linux_a_cgroup_file_not_utf8_is_unreadable_or_skipped(tmp_path: Path):
    for pid in (100, 61):
        d = tmp_path / "proc" / str(pid)
        d.mkdir(parents=True)
        (d / "cgroup").write_bytes(
            unified("/system.slice/x.service").encode().replace(b"x", b"\xff")
        )
    ps = fake_psutil([Proc(100, children=[])])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset(), UNREADABLE)
    cgroup_line(tmp_path, 62, unified("/system.slice/a.service"))
    procs = fake_psutil([Proc(61, "ollama"), Proc(62, "ollama")])
    host = linux_host(tmp_path, procs, Runs(Ran(0, "0\n")))
    assert host.find_ollama_service("ollama.service") == Found("a.service", "only match")


@pytest.mark.td("CP7")
def test_linux_the_default_running(tmp_path: Path):
    runs = Runs(Ran(0, "1234\n"))
    host = linux_host(tmp_path, Untouchable("psutil"), runs)
    assert host.find_ollama_service("ollama.service") == Found("ollama.service", "default")
    assert runs.calls[0][0][-1] == "ollama.service"
    assert runs.calls[0][1] == 2.0


@pytest.mark.td("CP7")
def test_linux_one_unit_holding_ollama_is_the_only_match(tmp_path: Path):
    cgroup_line(
        tmp_path, 60, entry(1, "name=systemd", "/x") + unified("/system.slice/custom-llm.service")
    )
    cgroup_line(tmp_path, 61, unified("/system.slice/custom-llm.service"))
    cgroup_line(tmp_path, 70, unified("/system.slice/game.service"))
    procs = [Proc(60, "/opt/ollama/bin/ollama"), Proc(61, "ollama_llama_server"), Proc(70, "game")]
    host = linux_host(tmp_path, fake_psutil(procs), Runs(Ran(0, "0\n")))
    assert host.find_ollama_service("ollama.service") == Found("custom-llm.service", "only match")


@pytest.mark.td("CP7")
def test_linux_no_match_and_several_match(tmp_path: Path):
    cgroup_line(tmp_path, 60, unified("/user.slice/user-1000.slice/session-2.scope"))
    cgroup_line(tmp_path, 61, unified("/system.slice/a.service"))
    cgroup_line(tmp_path, 62, unified("/system.slice/b.service"))
    cgroup_line(tmp_path, 63, "12:pids:/system.slice/c.service\n")  # no unified line
    lone = [Proc(60, "ollama"), Proc(63, "ollama"), Proc(64, "ollama")]  # 64: no cgroup file
    host = linux_host(tmp_path, fake_psutil(lone), Runs(Ran(1, "")))
    assert host.find_ollama_service("ollama.service") == Found(None, "no match")
    two = [Proc(61, "ollama"), Proc(62, "ollama"), Proc(65, NoSuchProcess), Proc(66, AccessDenied)]
    host = linux_host(tmp_path, fake_psutil(two), Runs(Ran(None, "")))
    assert host.find_ollama_service("ollama.service") == Found(None, "several match")


@pytest.mark.td("CP7")
def test_linux_an_unreadable_process_first_does_not_end_the_search(tmp_path: Path):
    cgroup_line(tmp_path, 61, unified("/system.slice/a.service"))
    procs = [Proc(60, "ollama"), Proc(61, "ollama")]  # 60 has no cgroup file
    host = linux_host(tmp_path, fake_psutil(procs), Runs(Ran(0, "0\n")))
    assert host.find_ollama_service("ollama.service") == Found("a.service", "only match")


@pytest.mark.td("CP7")
def test_linux_a_cgroup_entry_that_is_not_a_pid_is_skipped(tmp_path: Path):
    cgroup_line(tmp_path, 100, unified(UNIT))
    cgroup_procs(tmp_path, UNIT, [100, "x", 555])
    ps = fake_psutil([Proc(100, children=[])])
    tree = linux_host(tmp_path, ps, Runs(Ran(0, "100"))).service_tree("ollama.service", 5)
    assert tree == Tree(frozenset({100, 555}), None)


@pytest.mark.td("CP7")
def test_darwin_has_no_lookup():
    host = RealHost(f"http://{LOOPBACK}:9", psutil_module=Untouchable("psutil"), platform="darwin")
    host.run = Runs()  # type: ignore[method-assign]
    assert host.find_ollama_service("org.seriatim.ollama") == Found(None, "not supported")
    assert host.run.calls == []  # type: ignore[attr-defined]


# --- CP8: api_ps ----------------------------------------------------------------------------------


def respond(
    status: str, body: bytes = b"", *headers: str
) -> Callable[[RawUpstream, socket.socket], None]:
    def handler(up: RawUpstream, conn: socket.socket) -> None:
        up.read(conn)
        head = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", *headers, "", ""]
        conn.sendall("\r\n".join(head).encode() + body)

    return handler


MODELS = b'{"models": [{"name": "m", "size": 1, "size_vram": 1}]}'


@pytest.fixture
def upstream():
    started: list[RawUpstream] = []

    def start(handler: Callable[[RawUpstream, socket.socket], None]) -> RawUpstream:
        started.append(RawUpstream(handler).start())
        return started[-1]

    yield start
    for up in started:
        up.stop()


@pytest.mark.td("CP8")
def test_a_200_gives_its_models(upstream):
    up = upstream(respond("200 OK", MODELS, "Content-Type: application/json"))
    assert RealHost(up.url).api_ps(2) == ([{"name": "m", "size": 1, "size_vram": 1}], None)
    (request,) = up.requests
    assert request.startswith(b"GET /api/ps HTTP/1.1\r\n")
    assert b"\r\naccept-encoding: identity\r\n" in request.lower()


@pytest.mark.td("CP8")
def test_nothing_listening_is_unreachable():
    with socket.socket() as s:
        s.bind((LOOPBACK, 0))
        port = s.getsockname()[1]
    assert RealHost(f"http://{LOOPBACK}:{port}").api_ps(2) == (None, OLLAMA_UNREACHABLE)


@pytest.mark.td("CP8")
def test_a_500_is_s4as_fixed_error(upstream):
    up = upstream(respond("500 Internal Server Error", b"secret"))
    assert RealHost(up.url).api_ps(2) == (None, "ollama answered 500")


@pytest.mark.td("CP8")
def test_a_body_past_the_cap_is_too_large_and_read_no_further(upstream):
    def endless(up: RawUpstream, conn: socket.socket) -> None:
        up.read(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        chunk = b"%x\r\n%s\r\n" % (CHUNK, b" " * CHUNK)
        while True:
            conn.sendall(chunk)

    up = upstream(endless)
    t0 = time.perf_counter()
    assert RealHost(up.url).api_ps(10) == (None, PS_TOO_LARGE)
    assert time.perf_counter() - t0 < 10  # an endless body: it stopped reading at the cap
    assert PS_BODY_CAP == OUTPUT_CAP == 1_048_576


@pytest.mark.td("CP8")
def test_a_dripping_body_ends_at_the_deadline_and_its_connection_closes(upstream):
    closed = threading.Event()
    connections: list[int] = []

    def drip(up: RawUpstream, conn: socket.socket) -> None:
        up.read(conn)
        connections.append(1)
        if len(connections) > 1:
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(MODELS), MODELS))
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
        try:
            for _ in range(2000):
                conn.sendall(b" " * 8)
                time.sleep(0.02)
        except OSError:
            closed.set()

    up = upstream(drip)
    host = RealHost(up.url)
    t0 = time.perf_counter()
    assert host.api_ps(0.5) == (None, OLLAMA_UNREACHABLE)
    assert time.perf_counter() - t0 < 0.5 + TIMING_BOUND_S
    assert closed.wait(0.5 + TIMING_BOUND_S + 1)  # within one read timeout, and a send
    end = time.monotonic() + 0.5 + TIMING_BOUND_S
    while time.monotonic() < end and any(
        t.name == "seriatim-capacity-ps" for t in threading.enumerate()
    ):
        time.sleep(0.01)
    assert not any(t.name == "seriatim-capacity-ps" for t in threading.enumerate())
    assert host.api_ps(2) == ([{"name": "m", "size": 1, "size_vram": 1}], None)


@pytest.mark.td("CP8")
def test_while_a_helper_held_by_dripping_headers_lives_no_other_starts(upstream):
    stop = threading.Event()

    def drip_headers(up: RawUpstream, conn: socket.socket) -> None:
        up.read(conn)
        if up.accepted > 1:
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(MODELS), MODELS))
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\n")
        while not stop.wait(0.05):  # each read inside its timeout; the headers never end
            conn.sendall(b"X-Drip: 1\r\n")

    up = upstream(drip_headers)
    host = RealHost(up.url)
    try:
        t0 = time.perf_counter()
        assert host.api_ps(0.3) == (None, OLLAMA_UNREACHABLE)
        assert time.perf_counter() - t0 < 0.3 + TIMING_BOUND_S
        assert host._ps_helper is not None and host._ps_helper.is_alive()
        t0 = time.perf_counter()
        assert host.api_ps(2) == (None, OLLAMA_UNREACHABLE)
        assert time.perf_counter() - t0 < TIMING_BOUND_S
        assert up.accepted == 1  # no other helper, no other connection
    finally:
        stop.set()
    host._ps_helper.join(WAIT_S)
    assert host.api_ps(2) == ([{"name": "m", "size": 1, "size_vram": 1}], None)


@pytest.mark.td("CP8")
def test_an_environment_proxy_is_never_used(upstream, monkeypatch):
    with socket.socket() as s:
        s.bind((LOOPBACK, 0))
        dead = f"http://{LOOPBACK}:{s.getsockname()[1]}"
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(var, dead)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    up = upstream(respond("200 OK", MODELS))
    assert RealHost(up.url).api_ps(2)[1] is None


@pytest.mark.td("CP8")
def test_a_redirect_is_not_followed(upstream):
    up = upstream(respond("302 Found", b"", "Location: /api/other"))
    assert RealHost(up.url).api_ps(2) == (None, "ollama answered 302")
    assert len(up.requests) == 1


@pytest.mark.td("CP8")
def test_another_content_encoding_is_unreadable_and_its_body_unread(upstream):
    def gzip_header_only(up: RawUpstream, conn: socket.socket) -> None:
        up.read(conn)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 50\r\n\r\n")
        time.sleep(3)  # the body never comes: reading it would time out

    up = upstream(gzip_header_only)
    t0 = time.perf_counter()
    assert RealHost(up.url).api_ps(2) == (None, PS_UNREADABLE)
    assert time.perf_counter() - t0 < 1


def test_no_time_left_is_unreachable_at_once(upstream):
    up = upstream(respond("200 OK", MODELS))
    assert RealHost(up.url).api_ps(0) == (None, OLLAMA_UNREACHABLE)
    assert RealHost(up.url)._read_ps(time.monotonic() - 1) == (None, OLLAMA_UNREACHABLE)
