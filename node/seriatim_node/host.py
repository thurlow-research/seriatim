"""The real host: every OS call the capacity probes make (TD-slice-4b §2.4).

`RealHost` implements `capacity.Host`:

- `which`: a command's absolute path, from `PATH`'s absolute entries only;
- `run`: a command in a process group (a job object on Windows) of its own, its output read
  up to `OUTPUT_CAP`, killed with its group on a timeout or past the cap, and abandoned if
  the kill doesn't reach it within `KILL_WAIT_S`; while another run is in flight, or an
  abandoned child or its reader lives, `run` starts nothing;
- `api_ps`: Ollama's `/api/ps` through a client of its own, made per call, the whole read
  bounded by the time left;
- `service_tree`: the Ollama service's PID from the Service Control Manager or systemd, its
  descendants, and on Linux its cgroup's PIDs;
- `find_ollama_service`: the capture tool's lookup of the service that runs Ollama;
- `sysctl` and `metal`: macOS's figures, through `ctypes` and PyObjC.

The `psutil` module, the `/proc` and `/sys/fs/cgroup` roots and the platform are constructor
arguments, so CP7 runs every platform's lookup on any OS. `which` and the lookups follow the
given platform; `run`, `sysctl` and `metal` are the real OS's, whatever platform is given.
"""
# CI: a push to main that changes this file mutates all of it (SPEC REQ-61; TD-slice-1 Appendix B).

from __future__ import annotations

import ctypes
import errno
import functools
import http.cookiejar
import importlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import psutil

from seriatim_node import status
from seriatim_node.capacity import (
    COMMAND_TIMEOUT_S,
    KILL_WAIT_S,
    MIB,
    Found,
    Metal,
    PsRead,
    Ran,
    Sysctl,
    SysctlFailed,
    SysctlMissing,
    Tree,
)
from seriatim_node.probe_raw import _DECIMAL, is_ollama  # _DECIMAL: at most 30 ASCII digits

OUTPUT_CAP = 1 * MIB  # a command's output past this is malformed, and is never held whole
PS_BODY_CAP = 1 * MIB  # `/api/ps`'s body, as S4a's `status.BODY_LIMIT`
CHUNK = 64 * 1024  # each read of a command's output
NOT_STARTED = 127  # the exit code of a command that can't be started, as a shell reports it

# `Tree.error` (§4): each makes attribution unavailable, never an `nvidia-smi` error.
NOT_FOUND = "Ollama service not found"
UNREADABLE = "Ollama's process tree is not readable"
NO_ANSWER = "service manager did not answer"
NOT_SUPPORTED = "service lookup is not supported on this platform"
CGROUP_V1 = "cgroup v1: re-parented runners are not found"

Popen = Callable[..., subprocess.Popen[bytes]]


class _Output:
    """A command's output, read by a daemon thread in `CHUNK`s until end of file or until it
    passes `OUTPUT_CAP`, so it is never held whole beyond the cap."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.buf = bytearray()
        self.overflow = False
        self.done = threading.Event()
        self._pipe = proc.stdout
        threading.Thread(target=self._read, name="seriatim-capacity-run", daemon=True).start()

    def _read(self) -> None:
        assert self._pipe is not None  # stdout=PIPE
        try:
            while chunk := os.read(self._pipe.fileno(), CHUNK):
                self.buf += chunk
                if len(self.buf) > OUTPUT_CAP:
                    self.overflow = True
                    break
        except (OSError, ValueError):  # the pipe closed under it: the run has ended
            pass
        finally:
            self.done.set()


class RealHost:
    """The machine (§2.4). `platform` decides `which` and the service lookups; the tests
    inject it with a fake `psutil` and roots."""

    def __init__(
        self,
        ollama_url: str,
        *,
        psutil_module: ModuleType = psutil,
        proc_root: Path = Path("/proc"),
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        platform: str = sys.platform,
        environ: Mapping[str, str] = os.environ,
        popen: Popen = subprocess.Popen,
    ) -> None:
        self.platform = platform
        self._url = ollama_url
        self._ps: Any = psutil_module  # typed as a module: its Windows calls exist on Windows
        self._proc = proc_root
        self._cgroup = cgroup_root
        self._environ = environ
        self._popen = popen
        self._lock = threading.Lock()
        self._busy = False  # a run in flight
        self._abandoned: tuple[subprocess.Popen[bytes], int | None, _Output] | None = None
        self._ps_helper: threading.Thread | None = None

    # --- which ------------------------------------------------------------------------------------

    def which(self, name: str) -> str | None:
        """The first match on `PATH`'s absolute entries, never the current directory; on
        Windows each `PATHEXT` extension too, lower-cased."""
        windows = self.platform == "win32"
        names = [name]
        if windows:
            exts = self._environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
            names += [name + e.lower() for e in exts if e]
        for entry in self._environ.get("PATH", "").split(";" if windows else ":"):
            if not entry or not os.path.isabs(entry):
                continue
            for n in names:
                path = os.path.join(entry, n)
                if os.path.isfile(path) and (windows or os.access(path, os.X_OK)):
                    return path
        return None

    # --- run --------------------------------------------------------------------------------------

    def run(self, argv: Sequence[str], timeout_s: float) -> Ran:
        """`argv`, no shell, stdin and stderr closed, its output bounded (§2.4). Returns within
        `timeout_s + KILL_WAIT_S`: `Ran(None, "")` on a timeout, `overflow=True` past the cap,
        `Ran(NOT_STARTED, "")` when it can't be started, and `refused=True` at once while
        another run is in flight or an abandoned child or its reader still lives. No time left
        is a timeout at once, with nothing started."""
        if timeout_s <= 0:
            return Ran(None, "")
        with self._lock:
            if self._busy or self._stuck():
                return Ran(None, "", refused=True)
            self._busy = True
        try:
            return self._run(argv, timeout_s)
        finally:
            with self._lock:
                self._busy = False

    def _stuck(self) -> bool:
        """Whether the abandoned child or its reader still lives. Once both have ended, the
        child is dropped and its job handle and pipe closed. Called under the lock."""
        if self._abandoned is None:
            return False
        proc, job, out = self._abandoned
        if proc.poll() is None or not out.done.is_set():
            return True
        _close(job, proc)
        self._abandoned = None
        return False

    def _run(self, argv: Sequence[str], timeout_s: float) -> Ran:
        start = time.monotonic()
        try:
            proc, job = self._start(argv)
        except OSError:  # gone since `which`, or not executable: nothing was started
            return Ran(NOT_STARTED, "")
        try:
            out = _Output(proc)
        except BaseException:  # no reader thread: kill the child and close what it holds
            self._kill(proc, job)
            try:
                proc.wait(KILL_WAIT_S)
            except subprocess.TimeoutExpired:
                pass
            _close(job, proc)
            raise
        if out.done.wait(max(0.0, timeout_s - (time.monotonic() - start))) and not out.overflow:
            try:
                code = proc.wait(max(0.0, timeout_s - (time.monotonic() - start)))
            except subprocess.TimeoutExpired:
                pass
            else:
                _close(job, proc)
                return Ran(code, out.buf.decode("utf-8", errors="replace"))
        self._kill(proc, job)
        until = time.monotonic() + KILL_WAIT_S
        reaped: int | None = None
        if out.done.wait(KILL_WAIT_S):
            try:
                reaped = proc.wait(max(0.0, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        if reaped is None:  # the child, or a grandchild holding the pipe, outlived the kill
            with self._lock:  # abandoned with its reader, a daemon thread
                self._abandoned = (proc, job, out)
        else:
            _close(job, proc)
        if out.overflow:
            return Ran(reaped, "", overflow=True)
        return Ran(None, "")

    def _start(self, argv: Sequence[str]) -> tuple[subprocess.Popen[bytes], int | None]:
        """The child, in a process group of its own; on Windows, in a job object too."""
        kw: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            proc = self._popen(list(argv), **kw)
            return proc, _windows_job(proc)
        kw["start_new_session"] = True
        return self._popen(list(argv), **kw), None

    def _kill(self, proc: subprocess.Popen[bytes], job: int | None) -> None:
        """Kill the child's whole group, so a grandchild holding the pipe dies too."""
        try:
            if sys.platform == "win32":
                if job is None or not _kernel32().TerminateJobObject(job, 1):
                    proc.kill()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:  # already gone
            pass

    # --- /api/ps ----------------------------------------------------------------------------------

    def api_ps(self, timeout_s: float) -> PsRead:
        """`/api/ps` in a daemon helper thread joined for `timeout_s`, so a body that drips
        still ends at the deadline, as `ollama unreachable`. Its result goes through
        `status.loaded_models`, with S4a's fixed errors (CP8). While an earlier call's helper
        still lives (headers that drip keep each read inside its timeout), it is
        `ollama unreachable` at once, with no helper started, so at most one is stuck. The
        helper is started under the lock, so a second caller always sees it alive. No time
        left is `ollama unreachable` at once, with no helper."""
        if timeout_s <= 0:
            return None, status.OLLAMA_UNREACHABLE
        deadline = time.monotonic() + timeout_s
        box: list[status.Read] = []

        def work() -> None:
            box.append(self._read_ps(deadline))

        with self._lock:
            if self._ps_helper is not None and self._ps_helper.is_alive():
                return None, status.OLLAMA_UNREACHABLE
            helper = threading.Thread(target=work, name="seriatim-capacity-ps", daemon=True)
            helper.start()  # under the lock: a helper stored but not started isn't alive
            self._ps_helper = helper
        helper.join(timeout_s)
        if not box:
            return None, status.OLLAMA_UNREACHABLE
        return status.loaded_models(*box[0])

    def _read_ps(self, deadline: float) -> status.Read:
        """One `GET /api/ps` through a client made for it and closed with it: `app.new_client`'s
        settings, restated except `verify` (#183: this runs off the event loop, so its default
        TLS context costs no request), one connection, every phase's timeout the time left. The
        body is read as `status.read` reads it, and the deadline is checked between chunks."""
        left = deadline - time.monotonic()
        if left <= 0:
            return None, status.OLLAMA_UNREACHABLE
        client = httpx.Client(
            base_url=self._url,
            http1=True,
            http2=False,
            trust_env=False,
            follow_redirects=False,
            headers={},
            cookies=http.cookiejar.CookieJar(
                policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
            ),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            timeout=httpx.Timeout(left),
        )
        try:
            with client.stream("GET", status.PS_PATH, headers=status.IDENTITY) as resp:
                if resp.status_code != 200:
                    return httpx.Response(resp.status_code), None
                encoding = resp.headers.get("content-encoding", "identity")
                if encoding.strip().lower() != "identity":
                    return None, status.PS_UNREADABLE
                body = bytearray()
                for chunk in resp.iter_raw():
                    if time.monotonic() >= deadline:
                        return None, status.OLLAMA_UNREACHABLE
                    body += chunk
                    if len(body) > PS_BODY_CAP:
                        return None, status.PS_TOO_LARGE
        except httpx.TransportError:
            return None, status.OLLAMA_UNREACHABLE
        finally:
            client.close()
        return httpx.Response(200, content=bytes(body)), None

    # --- The service's process tree ---------------------------------------------------------------

    def service_tree(self, service: str, timeout_s: float) -> Tree:
        """The service's PID, its descendants, and on Linux its cgroup's PIDs (Q8)."""
        if self.platform == "darwin":
            return Tree(frozenset(), NOT_SUPPORTED)
        if self.platform == "win32":
            pid, error = self._windows_pid(service)
        else:
            pid, error = self._systemd_pid(service, timeout_s)
        if error is not None:
            return Tree(frozenset(), error)
        assert pid is not None
        pids = {pid}
        warnings: tuple[str, ...] = ()
        try:
            if self.platform != "win32":
                cgroup = self._cgroup_pids(pid)
                if cgroup is None:
                    warnings = (CGROUP_V1,)
                else:
                    pids |= cgroup
            pids |= {c.pid for c in self._ps.Process(pid).children(recursive=True)}
        except self._ps.NoSuchProcess:
            pass
        except (self._ps.AccessDenied, OSError):
            return Tree(frozenset(), UNREADABLE)
        return Tree(frozenset(pids), None, warnings)

    def _windows_pid(self, service: str) -> tuple[int | None, str | None]:
        try:
            pid = self._ps.win_service_get(service).pid()
        except self._ps.NoSuchProcess:
            return None, NOT_FOUND
        except (self._ps.AccessDenied, OSError):
            return None, UNREADABLE
        if not pid:  # stopped: 0 or None
            return None, NOT_FOUND
        return int(pid), None

    def _systemd_pid(self, unit: str, timeout_s: float) -> tuple[int | None, str | None]:
        systemctl = self.which("systemctl")
        if systemctl is None:  # no systemd: no service to find
            return None, NOT_FOUND
        argv = [systemctl, "show", "--property=MainPID", "--value", "--", unit]
        r = self.run(argv, min(COMMAND_TIMEOUT_S, timeout_s))
        if r.exit_code is None:  # a timeout, or refused
            return None, NO_ANSWER
        value = r.stdout.strip()
        if r.exit_code != 0 or not _DECIMAL.fullmatch(value) or int(value) == 0:
            return None, NOT_FOUND
        return int(value), None

    def _unified(self, pid: int) -> str | None:
        """The unified-hierarchy line's cgroup path of `/proc/<pid>/cgroup` (hierarchy ID 0,
        no controllers), or None without one. Raises `OSError`."""
        text = _text(self._proc / str(pid) / "cgroup")
        for line in text.splitlines():
            hierarchy, _, rest = line.partition(":")
            controllers, _, path = rest.partition(":")
            if hierarchy == "0" and controllers == "":
                return path
        return None

    def _cgroup_pids(self, pid: int) -> set[int] | None:
        """Every PID in the process's unified cgroup, or None on cgroup v1. Raises `OSError`
        for a cgroup that can't be read, which the caller makes the tree's error. On a
        hybrid host (systemd's v1 layout with the unified hierarchy beside it) the root has
        no `cgroup.controllers` and the unified hierarchy is mounted at `unified/`."""
        path = self._unified(pid)
        if path is None:
            return None
        root = self._cgroup
        if not (root / "cgroup.controllers").exists() and (root / "unified").is_dir():
            root = root / "unified"
        procs = _text(root / path.lstrip("/") / "cgroup.procs")
        return {int(p) for p in procs.split() if _DECIMAL.fullmatch(p)}

    # --- The capture tool's lookup ----------------------------------------------------------------

    def find_ollama_service(self, default: str) -> Found:
        """The default service if it runs; else the one service whose process tree holds an
        Ollama process (§2.4). An unreadable process or service only loses a match."""
        if self.platform == "darwin":
            return Found(None, "not supported")
        if self.platform == "win32":
            if self._windows_pid(default)[1] is None:
                return Found(default, "default")
            matches = self._windows_matches()
        else:
            if self._systemd_pid(default, COMMAND_TIMEOUT_S)[1] is None:
                return Found(default, "default")
            matches = self._systemd_matches()
        if len(matches) == 1:
            return Found(next(iter(matches)), "only match")
        return Found(None, "several match" if matches else "no match")

    def _ollama_processes(self) -> list[Any]:
        found = []
        for p in self._ps.process_iter():
            try:
                if is_ollama(p.name()):
                    found.append(p)
            except (self._ps.NoSuchProcess, self._ps.AccessDenied):
                pass
        return found

    def _windows_matches(self) -> set[str]:
        """Each running service whose PID is an Ollama process or an ancestor of one. A PID
        that hosts several services (a shared `svchost.exe`) is none of theirs: it is no
        evidence of an Ollama service (Task Scheduler's starts an Ollama under one)."""
        services: dict[int, str] = {}
        shared: set[int] = set()
        try:  # the iterator enumerates as it advances, so the loop itself can fail
            for svc in self._ps.win_service_iter():
                try:
                    pid = svc.pid()
                    if pid:
                        if int(pid) in services:
                            shared.add(int(pid))
                        services[int(pid)] = svc.name()
                except (self._ps.NoSuchProcess, self._ps.AccessDenied, OSError):
                    pass  # a restricted service: skipped, as an unreadable process is
        except (self._ps.NoSuchProcess, self._ps.AccessDenied, OSError):
            return set()  # the services can't be enumerated: no service is known to match
        for pid in shared:
            del services[pid]
        matches = set()
        for p in self._ollama_processes():
            try:
                line = {p.pid} | {a.pid for a in p.parents()}
            except (self._ps.NoSuchProcess, self._ps.AccessDenied):
                continue
            matches |= {services[pid] for pid in line if pid in services}
        return matches

    def _systemd_matches(self) -> set[str]:
        """Each system unit whose unified cgroup holds an Ollama process. Only a path under
        `/system.slice/` names one: a `systemctl --user` unit (under `/user.slice/`) is not
        the system manager's, which `service_tree` asks."""
        matches = set()
        for p in self._ollama_processes():
            try:
                path = self._unified(p.pid)
            except OSError:
                continue
            if path is None or not path.startswith("/system.slice/"):
                continue
            unit = path.rsplit("/", 1)[-1]
            if unit.endswith(".service"):
                matches.add(unit)
        return matches

    # --- macOS ------------------------------------------------------------------------------------

    def sysctl(self, name: str) -> Sysctl:
        """`sysctlbyname` (Q17): an integer of the size the OID gives (4 or 8 bytes).
        `ENOENT` is `SysctlMissing`; any other errno or size, and every call off macOS,
        `SysctlFailed`."""
        if sys.platform != "darwin":
            return SysctlFailed()
        libc = ctypes.CDLL(None, use_errno=True)
        oid = name.encode()
        size = ctypes.c_size_t(0)
        if libc.sysctlbyname(oid, None, ctypes.byref(size), None, ctypes.c_size_t(0)):
            return SysctlMissing() if ctypes.get_errno() == errno.ENOENT else SysctlFailed()
        value: ctypes.c_int32 | ctypes.c_int64
        if size.value == 4:
            value = ctypes.c_int32()
        elif size.value == 8:
            value = ctypes.c_int64()
        else:
            return SysctlFailed()
        if libc.sysctlbyname(
            oid, ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)
        ):
            return SysctlFailed()
        return int(value.value)

    def metal(self) -> Metal | None:
        """The default Metal device's unified memory and working-set budget, or None when the
        binding isn't installed, its import fails, there is no device, or any call raises.
        Imported on first use, in the measurement's thread."""
        try:
            # PyObjC ships no stubs: imported by name, so its module is typed `ModuleType`.
            binding = importlib.import_module("Metal")
            device = binding.MTLCreateSystemDefaultDevice()
            if device is None:
                return None
            return Metal(
                bool(device.hasUnifiedMemory()), int(device.recommendedMaxWorkingSetSize())
            )
        except Exception:
            return None


# --- Windows job objects --------------------------------------------------------------------------


@functools.cache
def _kernel32() -> Any:
    """kernel32's job-object calls, typed, so a handle is passed whole on 64-bit Windows
    (ctypes would otherwise convert it as a C int)."""
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]  # Windows only
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.AssignProcessToJobObject.restype = wintypes.BOOL
    k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateJobObject.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    return k


def _windows_job(proc: subprocess.Popen[bytes]) -> int | None:
    """A job object holding `proc`, so the kill reaches its grandchildren; None if it can't
    be made. A grandchild started before the assignment escapes it (§2.4, "Limits")."""
    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    if not k.AssignProcessToJobObject(job, int(proc._handle)):  # type: ignore[attr-defined]  # Popen's Windows handle
        k.CloseHandle(job)
        return None
    return int(job)


def _text(path: Path) -> str:
    """A file's text as UTF-8. Raises `OSError`, for a file that isn't UTF-8 too (a cgroup
    name can hold any bytes), so the caller makes either the tree's error."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise OSError(errno.EILSEQ, "not UTF-8", str(path)) from None


def _close(job: int | None, proc: subprocess.Popen[bytes]) -> None:
    """A finished run's job handle and pipe."""
    if job is not None:
        _kernel32().CloseHandle(job)
    if proc.stdout is not None:
        proc.stdout.close()
