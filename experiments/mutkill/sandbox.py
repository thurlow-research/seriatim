"""The sandbox one run of a generated test is made in, and the supervisor that watches it (#335;
README.md, "Where a generated test runs").

A generated test is untrusted code.  ``run`` starts it under ``bwrap``, in a cgroup of its own, and
reports what the supervisor saw (``result.Observed``), the bytes ``recorder.py`` sent and the end of
the run's output.  Linux only.

The harness needs a cgroup it may divide, and must be the only process in it:

    systemd-run --user --scope -p Delegate=yes <command>
"""

from __future__ import annotations

import ctypes
import os
import re
import selectors
import shutil
import struct
import subprocess
import sys
import sysconfig
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any

WORK = "/work"
SCRATCH = f"{WORK}/scratch"  # the one directory a run can write to; its working files go here
SENT_LIMIT = 8 * 1024 * 1024  # a run that sends more has lost messages, and cannot be scored
OUTPUT_LIMIT = 16 * 1024  # the end of the output, for a retry's feedback
GRACE = 10.0  # seconds a killed run has to end and close its pipes
# By machine: its audit architecture, then add_key, request_key and keyctl.
KEY_CALLS = {"x86_64": (0xC000003E, 248, 249, 250), "aarch64": (0xC00000B7, 217, 218, 219)}
# Asks for the caller's session keyring, and prints the answer and the error.
PROBE = (
    "import ctypes,sys; c=ctypes.CDLL(None,use_errno=True); "
    "print(c.syscall(int(sys.argv[1]),0,-3,0), ctypes.get_errno())"
)
# Says the sandbox is up, then becomes the command.  The command does not get the descriptor: the
# exec closes it.  A command that cannot be started adds "!" to it.
LAUNCH = (
    "import os,sys; fd=int(sys.argv[1]); os.set_inheritable(fd,False); os.write(fd,b'+')\n"
    "try: os.execv(sys.argv[2], sys.argv[2:])\n"
    "except OSError as error: os.write(fd,b'!'); print(error, file=sys.stderr); sys.exit(127)"
)


class SandboxError(Exception):
    """The sandbox cannot be built.  A harness that sees this runs nothing."""


@dataclass(frozen=True)
class Limits:
    seconds: float
    memory: int = 2 * 1024**3  # bytes, swap not allowed; the scratch directory counts towards it
    processes: int = 256  # threads count too


@dataclass(frozen=True)
class Seen:
    """What the supervisor saw, in the fields of ``result.Observed``, and what the run sent."""

    exit_status: int
    infra: bool
    timed_out: bool
    hit_limit: bool
    sent: bytes
    output: bytes
    lost: bool = False  # some of what the run sent was dropped


class Cgroups:
    """Makes one cgroup for each run, under the delegated cgroup the supervisor is in."""

    def __init__(self, own: Path | None = None) -> None:
        self.root = own or _own_cgroup()
        self.numbers = count()
        _refuse_shared(self.root)
        _, number = _keyctl()
        try:
            # A cgroup with processes of its own cannot hand controllers to its children.
            leaf = self.root / f"supervisor-{os.getpid()}"
            leaf.mkdir()
            (leaf / "cgroup.procs").write_text(str(os.getpid()))
            (self.root / "cgroup.subtree_control").write_text("+memory +pids")
        except OSError as error:
            raise SandboxError(f"no delegated cgroup of the harness's own: {error}") from error
        # A harness that cannot build the sandbox runs nothing, so one is built before any run.
        seen = run(
            self,
            [sys.executable, "-c", PROBE, str(number)],
            mounts=interpreter_mounts(),
            env={},
            limits=Limits(seconds=60),
        )
        if seen.infra or seen.exit_status != 0:
            raise SandboxError(f"the sandbox does not start: {seen.output!r}")
        # A run has the harness's uid, which opens that user's keys: it must not reach any.
        if seen.output.split() != [b"-1", b"1"]:  # EPERM
            raise SandboxError(f"a run can use the kernel's keys: {seen.output!r}")

    def new(self, limits: Limits) -> Path:
        group = self.root / f"run-{os.getpid()}-{next(self.numbers)}"
        group.mkdir()
        (group / "memory.max").write_text(str(limits.memory))
        (group / "memory.swap.max").write_text("0")
        (group / "memory.oom.group").write_text("1")
        (group / "pids.max").write_text(str(limits.processes))
        return group


def _own_cgroup(membership: Path = Path("/proc/self/cgroup")) -> Path:
    try:
        line = membership.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SandboxError(f"no cgroup: {error}") from error
    if not line.startswith("0::/") or "\n" in line:
        raise SandboxError("the host does not use cgroup v2 alone")
    # The root lets its processes stay beside its children, so nothing else would refuse it.
    if line == "0::/":
        raise SandboxError("the harness is in the root cgroup, not one of its own")
    return Path("/sys/fs/cgroup") / line.removeprefix("0::/")


def _refuse_shared(root: Path) -> None:
    """Refuse, before anything is written, a cgroup that is not the harness's alone."""
    try:
        owner = root.stat().st_uid
        processes = (root / "cgroup.procs").read_text(encoding="utf-8").split()
    except OSError as error:
        raise SandboxError(f"no delegated cgroup of the harness's own: {error}") from error
    if owner != os.getuid() or processes != [str(os.getpid())]:
        raise SandboxError(f"the cgroup is not the harness's alone: {root}")


def _key_calls() -> tuple[int, int, int, int]:
    calls = KEY_CALLS.get(os.uname().machine)
    if calls is None:
        raise SandboxError(f"no key calls known for this machine: {os.uname().machine}")
    return calls


def _no_keys() -> bytes:
    """The seccomp program for ``bwrap``: the key calls give EPERM, and so does every call made
    another way (another architecture, or x32), which would name them by other numbers."""
    arch, *calls = _key_calls()
    load, equal, at_least, answer = 0x20, 0x15, 0x35, 0x06  # BPF instructions
    program = [(load, 0, 0, 4), (equal, 0, 6, arch), (load, 0, 0, 0), (at_least, 4, 0, 0x40000000)]
    program += [(equal, 3 - n, 0, call) for n, call in enumerate(calls)]
    program += [(answer, 0, 0, 0x7FFF0000), (answer, 0, 0, 0x00050001)]  # allow; EPERM
    return b"".join(struct.pack("=HBBI", *instruction) for instruction in program)


def _keyctl() -> tuple[Callable[..., int], int]:
    """The C library's ``syscall`` and the number of ``keyctl``."""
    number = _key_calls()[3]
    library: Any = ctypes.CDLL(None, use_errno=True)
    return library.syscall, number


def _enter(group: Path, syscall: Callable[..., int], number: int) -> None:
    """In the child, before ``bwrap``: join the run's cgroup and a new, empty session keyring."""
    (group / "cgroup.procs").write_text("0")
    if syscall(number, 1, None) < 0:  # KEYCTL_JOIN_SESSION_KEYRING, with no name
        raise OSError(ctypes.get_errno(), "no new session keyring")


def _events(path: Path) -> dict[str, int]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return {name: int(value) for name, value in (line.split() for line in lines)}


def _limits(group: Path) -> tuple[bool, bool]:
    """Whether the run hit a limit of its own, and whether something outside it killed for memory.

    ``oom`` counts this cgroup reaching its own limit; ``oom_kill`` also counts a kill made
    because the host, or a cgroup above, ran out.
    """
    memory = _events(group / "memory.events")
    hit = bool(memory["oom"] or _events(group / "pids.events")["max"])
    return hit, bool(memory["oom_kill"] and not memory["oom"])


def interpreter_mounts(
    prefixes: Sequence[str] = (), executable: str = sys.executable
) -> list[tuple[Path, str]]:
    """The read-only mounts that let this interpreter and its packages run in the sandbox."""
    own = prefixes or (sys.prefix, sys.base_prefix)
    reals = {Path(prefix).resolve() for prefix in own}
    # A link on the way to the interpreter may name its prefix by another name.  Nothing else a
    # link passes through is mounted: ``~/.local/bin/python`` must not show all of ``~/.local``.
    aliases = [p for p in _linked_prefixes(executable) if Path(p).resolve() in reals]
    found: dict[str, Path] = {}
    for prefix in (*own, *aliases):
        real = Path(prefix).resolve()
        if Path.home().resolve().is_relative_to(real):
            raise SandboxError(f"the interpreter's prefix holds the home directory: {real}")
        # A link and its target are both mounted, since either may be named.
        for name in (prefix, str(real)):
            if not Path(name).is_relative_to("/usr"):
                for part in _runtime_files(real):
                    found[str(Path(name) / part)] = real / part
    return [(source, name) for name, source in sorted(found.items())]


def _runtime_files(prefix: Path) -> list[Path]:
    """What Python runs from in a prefix.  The rest is not mounted: a prefix may be shared, as
    ``~/.local`` is, and hold private files."""
    stdlib = Path(sysconfig.get_path("stdlib")).name  # "python3.13"
    wanted = [Path("pyvenv.cfg")]
    for lib in {"lib", sys.platlibdir}:
        wanted += [Path(lib, stdlib), Path(lib, f"{stdlib.replace('.', '')}.zip")]
        wanted += [path.relative_to(prefix) for path in prefix.glob(f"{lib}/libpython*")]
    wanted += [
        path.relative_to(prefix)
        for path in prefix.glob("bin/python*")
        if re.fullmatch(r"python(\d+(\.\d+)?t?)?", path.name)
    ]
    return [part for part in wanted if (prefix / part).exists()]


def _linked_prefixes(executable: str) -> list[str]:
    """The prefix of each link on the way to the real executable: ``<prefix>/bin/python``."""
    path, found = Path(executable), []
    while path.is_symlink():
        path = path.parent / path.readlink()
        found.append(str(path.parent.parent))
    return found


def bwrap_command(
    mounts: Sequence[tuple[Path, str]], env: Mapping[str, str], scratch_bytes: int
) -> list[str]:
    """``bwrap`` up to the command: of the host it shows ``/usr`` and ``mounts``, all read-only."""
    command = ["bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--cap-drop", "ALL"]
    command += ["--die-with-parent", "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("bin", "sbin", "lib", "lib64"):
        command += ["--symlink", f"usr/{name}", f"/{name}"]
    command += ["--proc", "/proc", "--dev", "/dev"]
    for source, target in mounts:
        # A link stays a link: a virtual environment's interpreter finds its libraries through it.
        if source.is_symlink():
            command += ["--symlink", str(source.readlink()), target]
        else:
            command += ["--ro-bind", str(source), target]
    command += ["--size", str(scratch_bytes), "--tmpfs", SCRATCH]
    command += ["--remount-ro", "/dev", "--remount-ro", "/", "--chdir", SCRATCH]
    for name, value in {"TMPDIR": SCRATCH, **env}.items():
        command += ["--setenv", name, value]
    return command


def run(
    cgroups: Cgroups,
    command: Sequence[str],
    *,
    mounts: Sequence[tuple[Path, str]],
    env: Mapping[str, str],
    limits: Limits,
    pipe_variable: str = "MUTKILL_PIPE_FD",
) -> Seen:
    """Run ``command`` (an absolute path first) in the sandbox.

    ``env`` is all the environment the command gets besides ``TMPDIR`` and ``pipe_variable``, which
    names the descriptor it writes its messages to.
    """
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise SandboxError("no bwrap")
    syscall, number = _keyctl()
    program = _no_keys()
    group = cgroups.new(limits)
    sent_read, sent_write = os.pipe()
    ready_read, ready_write = os.pipe()
    output_read, output_write = os.pipe()
    filter_read, filter_write = os.pipe()
    os.write(filter_write, program)  # far below what a pipe holds
    os.close(filter_write)
    whole = bwrap_command(mounts, {**env, pipe_variable: str(sent_write)}, limits.memory)
    whole[0] = bwrap
    whole += [
        "--seccomp",
        str(filter_read),
        "--",
        sys.executable,
        "-I",
        "-S",
        "-c",
        LAUNCH,
        str(ready_write),
        *command,
    ]
    kept: dict[int, bytearray] = {fd: bytearray() for fd in (sent_read, ready_read, output_read)}
    try:
        try:
            process = subprocess.Popen(
                whole,
                stdin=subprocess.DEVNULL,
                stdout=output_write,
                stderr=output_write,
                pass_fds=(sent_write, ready_write, filter_read),
                # bwrap stays in the sandbox as its first process, so /proc shows its environment.
                env={},
                preexec_fn=lambda: _enter(group, syscall, number),
            )
        finally:
            for fd in (sent_write, ready_write, output_write, filter_read):
                os.close(fd)
        timed_out = _watch(process, group, kept, output_read, limits.seconds)
        hit_limit, outside = _limits(group)
    except (OSError, subprocess.SubprocessError):
        return Seen(-1, True, False, False, b"", b"")
    finally:
        for fd in kept:
            os.close(fd)
        _remove(group)
    status = process.returncode
    # A signal to bwrap itself, with no limit of ours behind it, came from outside the run.
    ready = bytes(kept[ready_read])
    unstarted = b"!" in ready
    infra = outside or unstarted or (not (timed_out or hit_limit) and (status < 0 or not ready))
    return Seen(
        status,
        infra,
        timed_out,
        hit_limit,
        bytes(kept[sent_read]),
        bytes(kept[output_read]),
        lost=len(kept[sent_read]) > SENT_LIMIT,
    )


def _watch(
    process: subprocess.Popen[bytes],
    group: Path,
    kept: dict[int, bytearray],
    output: int,
    seconds: float,
) -> bool:
    """Read the pipes until the run ends, killing it at the time limit; True if it was reached.

    TimeoutError if the run has not ended ``GRACE`` seconds after it was killed.
    """
    deadline = time.monotonic() + seconds
    give_up: float | None = None
    timed_out = False
    with selectors.DefaultSelector() as selector:
        for fd in kept:
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map() or process.poll() is None:
            now = time.monotonic()
            ended = process.poll() is not None
            timed_out = timed_out or (not ended and now >= deadline)
            # Nothing of a finished run may stay behind to hold a pipe open.
            if ended or timed_out:
                _kill(group)
                give_up = give_up or now + GRACE
            if give_up is not None and now >= give_up:
                raise TimeoutError("a killed run did not end")
            for key, _ in selector.select(timeout=0.05):
                data = os.read(key.fd, 65536)
                if not data:
                    selector.unregister(key.fd)
                elif key.fd == output:
                    kept[key.fd] += data
                    del kept[key.fd][:-OUTPUT_LIMIT]
                elif len(kept[key.fd]) <= SENT_LIMIT:
                    kept[key.fd] += data
    return timed_out


def _kill(group: Path) -> None:
    (group / "cgroup.kill").write_text("1")


def _remove(group: Path) -> None:
    """Kill what is left of a run and drop its cgroup, which empties a moment after the kill."""
    _kill(group)
    for _ in range(100):
        try:
            group.rmdir()
            return
        except OSError:
            time.sleep(0.05)
    raise SandboxError(f"a run's processes did not die: {group.name}")
