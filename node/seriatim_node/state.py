"""The admin switch's durable state: `node-state.json` (SPEC REQ-19a; TD-slice-4c §2.1).

This module owns the file and nothing else: its format, the per-OS state directory, the
atomic and durable write (POSIX and Windows), the fail-closed read, the ownership check and
`seriatim-node init-state`. The switch that uses it, its admin lock and its commit point are
`admin.py`'s (S4c-2).

Every OS call of a write goes through an `Fs`, so tests inject a failure at each step (AS7,
AS8) without a real disk fault.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol

log = logging.getLogger(__name__)

FILE_NAME = "node-state.json"
FORMAT = 1
ZERO_EPOCH = "0" * 32
MISSING: Literal["state file missing"] = "state file missing"
UNREADABLE: Literal["state file unreadable"] = "state file unreadable"
NO_DIRECTORY = "state directory missing: re-run the install step"
MOVE_RETRIES = 5  # MoveFileExW's retries on a sharing or access-denied error (REQ-19a)
MOVE_RETRY_S = 0.1
_EPOCH = re.compile(r"[0-9a-f]{32}")  # fullmatch: no trailing newline
# RFC 3339 in UTC, as `admin._rfc3339` writes it; a fraction is accepted (fullmatch).
_SINCE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?Z", re.ASCII)
_FIELDS = ("offline", "reason", "since", "changed_by", "epoch", "revision")
_STALE = re.compile(r"node-state\.json\..+\.tmp")  # fullmatch
# Windows error codes MoveFileExW's failure is retried on.
_ERROR_ACCESS_DENIED = 5
_ERROR_SHARING_VIOLATION = 32


@dataclass(frozen=True)
class AdminState:
    """The persisted admin state (contract `AdminState`, without the derived light)."""

    offline: bool
    reason: str | None
    since: str | None  # RFC 3339 UTC
    changed_by: str | None  # the key id; None in test mode and after init-state
    epoch: str  # 32 lowercase hex characters, never the zero epoch
    revision: int  # >= 0


@dataclass(frozen=True)
class Lost:
    """No usable state: the node starts offline in a new epoch (REQ-19a). `reason` is the
    operator-facing one; `detail` says why, for the `ERROR` line."""

    reason: Literal["state file missing", "state file unreadable"]
    detail: str


@dataclass(frozen=True)
class Written:
    pass


@dataclass(frozen=True)
class FailedBefore:
    """Not committed: memory is unchanged, and so is the file unless `disk_changed`. From
    `write_atomic` it failed before the rename and the temporary file is gone. `disk_changed`
    is True only for the switch's `online` whose write landed in a directory the ownership
    check refused afterwards (#243 F1): the file there may now say online."""

    error: str
    disk_changed: bool = False


@dataclass(frozen=True)
class FailedAfter:
    """Failed after the rename, or (`written=False`) published in memory only. After the
    rename the file may hold the new state, which may not survive a power loss. `written`
    is False when the change is in memory only: the switch's `offline`
    into a directory the ownership check refuses (TD §2.1). The file there is then no record
    to rely on: refused before the rename it is unchanged, refused after it (#243 F3) it may
    already hold the new state."""

    error: str
    written: bool = True


WriteResult = Written | FailedBefore | FailedAfter


@dataclass(frozen=True)
class InitResult:
    outcome: Literal["created", "already", "unreadable", "failed"]
    detail: str = ""


def new_epoch() -> str:
    """32 random lowercase hex characters, never the zero epoch."""
    while True:
        epoch = secrets.token_hex(16)
        if epoch != ZERO_EPOCH:
            return epoch


def default_state_dir(platform: str = sys.platform, env: Mapping[str, str] = os.environ) -> Path:
    """The persistent state directory per OS (REQ-19a), separate from the lock directory."""
    if platform == "win32":
        return Path(env.get("ProgramData", r"C:\ProgramData")) / "seriatim" / "state"
    if platform == "darwin":
        return Path("/Library/Application Support/seriatim/state")
    return Path("/var/lib/seriatim")


# --- the file's format ---------------------------------------------------------------------


def encode(state: AdminState) -> bytes:
    return (json.dumps({"format": FORMAT, **asdict(state)}, indent=2) + "\n").encode()


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("a key appears twice")
    return doc


REASON_MAX = 200


def reason_problem(reason: object) -> str | None:
    """Why `reason` is not an acceptable offline reason, or None (REQ-19a): null, or a
    string of 1 to 200 characters each in a general category L, M, N, P or S, or U+0020,
    which is `str.isprintable()`. A lone surrogate is category Cs, so it is refused too."""
    if reason is None:
        return None
    if not isinstance(reason, str):
        return "reason is not a string or null"
    if not 1 <= len(reason) <= REASON_MAX:
        return f"reason is not 1 to {REASON_MAX} characters"
    if not reason.isprintable():
        return "reason has a character that is not printable"
    return None


def since_problem(since: object) -> str | None:
    """Why `since` is not a timestamp the switch writes, or None: null, or RFC 3339 in UTC
    naming a real instant (`2026-12-11T06:45:00Z`). This is a strict subset of the
    contract's `date-time`: uppercase `T` and `Z`, at most 9 fraction digits, no leap
    second, a year from 0001."""
    if since is None:
        return None
    if not isinstance(since, str) or not _SINCE.fullmatch(since):
        return "since is not an RFC 3339 UTC timestamp"
    try:
        datetime.strptime(since[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return "since is not an RFC 3339 UTC timestamp"
    return None


def decode(data: bytes) -> AdminState:
    """The state in `data`, or `ValueError` naming what is wrong. Strict (TD §2.1): exactly
    the six fields and `format: 1`, each of its type."""
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"not JSON: {e}") from None
    except RecursionError:  # nesting deeper than the decoder can follow
        raise ValueError("not JSON: nested too deeply") from None
    if not isinstance(doc, dict):
        raise ValueError("not a JSON object")
    keys = set(doc)
    expected = {"format", *_FIELDS}
    if keys != expected:
        extra, missing = sorted(keys - expected), sorted(expected - keys)
        raise ValueError(f"keys: extra {extra}, missing {missing}")
    if type(doc["format"]) is not int or doc["format"] != FORMAT:
        raise ValueError(f"format {doc['format']!r}")
    if type(doc["offline"]) is not bool:
        raise ValueError("offline is not a boolean")
    for name in ("reason", "since", "changed_by"):
        if doc[name] is not None and not isinstance(doc[name], str):
            raise ValueError(f"{name} is not a string or null")
        # JSON's `\ud800` escape decodes to a lone surrogate, which status's UTF-8 answer
        # could not encode (#209, #231): such a file is unreadable.
        if isinstance(doc[name], str) and not doc[name].isascii():
            try:
                doc[name].encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"{name} has a lone surrogate") from None
    if (problem := reason_problem(doc["reason"])) is not None:
        raise ValueError(problem)
    if (problem := since_problem(doc["since"])) is not None:
        raise ValueError(problem)
    epoch = doc["epoch"]
    if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch) or epoch == ZERO_EPOCH:
        raise ValueError("epoch is not 32 lowercase hex characters, or is the zero epoch")
    if type(doc["revision"]) is not int or doc["revision"] < 0:
        raise ValueError("revision is not an integer >= 0")
    if not doc["offline"] and doc["reason"] is not None:
        raise ValueError("an online state with a reason")
    return AdminState(**{name: doc[name] for name in _FIELDS})


# --- the OS seam ---------------------------------------------------------------------------


class Fs(Protocol):
    def exists(self, path: Path) -> bool: ...
    def mkdir(self, path: Path, mode: int) -> None: ...
    def open_excl(self, path: Path, mode: int) -> int: ...
    def write(self, fd: int, data: bytes) -> None: ...
    def fsync(self, fd: int) -> None: ...
    def close(self, fd: int) -> None: ...
    def replace(self, src: Path, dst: Path) -> None: ...
    def fsync_dir(self, path: Path) -> None: ...
    def move_file_ex(self, src: Path, dst: Path) -> None: ...
    def remove(self, path: Path) -> None: ...


def _full_fsync(fd: int) -> None:
    """fsync, or on macOS `F_FULLFSYNC`, since macOS's fsync doesn't flush the drive's cache."""
    if sys.platform == "darwin":  # pragma: no cover - macOS only
        import errno
        import fcntl

        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)  # type: ignore[attr-defined,unused-ignore]
            return
        except OSError as e:
            # A file system without F_FULLFSYNC (not APFS or HFS+) refuses it: plain fsync.
            if e.errno not in (errno.ENOTSUP, errno.EINVAL):
                raise
    os.fsync(fd)


class RealFs:
    """The real OS calls (the default `Fs`)."""

    def exists(self, path: Path) -> bool:
        return os.path.lexists(path)

    def mkdir(self, path: Path, mode: int) -> None:
        os.mkdir(path, mode)
        if sys.platform != "win32":
            os.chmod(path, mode)  # the umask may have taken bits off; never adds any
            self.fsync_dir(path.parent)  # the new entry survives a power loss

    def open_excl(self, path: Path, mode: int) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        return os.open(path, flags, mode)

    def write(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]

    def fsync(self, fd: int) -> None:
        _full_fsync(fd)

    def close(self, fd: int) -> None:
        os.close(fd)

    def replace(self, src: Path, dst: Path) -> None:
        os.replace(src, dst)

    def fsync_dir(self, path: Path) -> None:
        fd = os.open(path, os.O_RDONLY)
        try:
            _full_fsync(fd)
        finally:
            os.close(fd)

    def move_file_ex(self, src: Path, dst: Path) -> None:  # pragma: no cover - Windows only
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        flags = 0x1 | 0x8  # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        if not kernel32.MoveFileExW(str(src), str(dst), flags):
            code = ctypes.get_last_error()  # type: ignore[attr-defined,unused-ignore]
            raise OSError(None, ctypes.FormatError(code), str(src), code)  # type: ignore[attr-defined,unused-ignore]

    def remove(self, path: Path) -> None:
        os.remove(path)


REAL_FS: Fs = RealFs()


# --- writing -------------------------------------------------------------------------------


def _discard(fs: Fs, path: Path) -> None:
    try:
        if fs.exists(path):
            fs.remove(path)
    except OSError as e:
        log.warning("cannot remove the temporary state file %s: %s", path, e)


def _retryable(e: OSError) -> bool:
    return getattr(e, "winerror", None) in (_ERROR_ACCESS_DENIED, _ERROR_SHARING_VIOLATION)


def write_atomic(
    directory: Path,
    state: AdminState,
    *,
    create_dir: bool = False,
    fs: Fs = REAL_FS,
    platform: str = sys.platform,
    sleep: Callable[[float], None] = time.sleep,
) -> WriteResult:
    """Write `state` atomically and durably (REQ-19a; TD §2.1). Runs in a worker thread.

    A missing directory is created (mode 0700) only with `create_dir`, which `init-state` and
    test mode pass: in production its parent is an administrator's, so it is the install
    step's to recreate (TD §2.1)."""
    if not fs.exists(directory):
        if not create_dir:
            return FailedBefore(NO_DIRECTORY)
        try:
            fs.mkdir(directory, 0o700)
        except OSError as e:
            return FailedBefore(f"cannot create {directory}: {e}")
    target = directory / FILE_NAME
    tmp = directory / f"{FILE_NAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        fd = fs.open_excl(tmp, 0o600)
    except OSError as e:
        return FailedBefore(f"cannot open {tmp}: {e}")
    try:
        try:
            fs.write(fd, encode(state))
            fs.fsync(fd)
        finally:
            fs.close(fd)
    except OSError as e:
        _discard(fs, tmp)
        return FailedBefore(f"cannot write {tmp}: {e}")

    if platform == "win32":
        return _move_windows(fs, tmp, target, sleep)
    try:
        fs.replace(tmp, target)
    except OSError as e:
        _discard(fs, tmp)
        return FailedBefore(f"cannot rename {tmp}: {e}")
    try:
        fs.fsync_dir(directory)
    except OSError as e:
        return FailedAfter(f"cannot fsync {directory}: {e}")
    return Written()


def _move_windows(fs: Fs, tmp: Path, target: Path, sleep: Callable[[float], None]) -> WriteResult:
    """MoveFileExW with write-through: the rename and its flush are one call, so on a failure
    the temporary file's existence says which side of the rename it is on (REQ-19a)."""
    for attempt in range(MOVE_RETRIES + 1):
        try:
            fs.move_file_ex(tmp, target)
            return Written()
        except OSError as e:
            if _retryable(e) and attempt < MOVE_RETRIES:
                sleep(MOVE_RETRY_S)
                continue
            if fs.exists(tmp):
                _discard(fs, tmp)
                return FailedBefore(f"cannot move {tmp}: {e}")
            return FailedAfter(f"the move of {tmp} failed after the rename: {e}")
    raise AssertionError("unreachable")  # pragma: no cover


def remove_stale(directory: Path, fs: Fs = REAL_FS) -> list[Path]:
    """Remove the temporary files a kill mid-write left (TD §2.1), after the file is read."""
    removed: list[Path] = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return removed
    for name in names:
        if _STALE.fullmatch(name):
            path = directory / name
            try:
                fs.remove(path)
                removed.append(path)
            except OSError as e:
                log.warning("cannot remove the stale temporary state file %s: %s", path, e)
    return removed


# --- reading -------------------------------------------------------------------------------


def check_ownership(
    directory: Path,
    test_mode: bool,
    *,
    lstat: Callable[[Path], os.stat_result] = os.lstat,
    euid: int | None = None,
    realpath: Callable[[str], str] = os.path.realpath,
) -> str | None:
    """None if `directory` and its parents are as REQ-19a requires on POSIX, else what is
    wrong, naming the path and the bit (TD §2.1). In test mode only the directory itself is
    checked, since CI's temporary directories sit under parents that are not root's.

    The directory itself must not be a symlink. Its parents are checked along their real
    path, so a root-owned symlink such as `/var` -> `/private/var` is followed and its
    target's chain is what is judged, never the link's own mode."""
    me = os.geteuid() if euid is None else euid  # type: ignore[attr-defined,unused-ignore]
    st = lstat(directory)
    if not stat.S_ISDIR(st.st_mode):
        return f"{directory} is not a directory"
    if st.st_uid != me:
        return f"{directory} is owned by uid {st.st_uid}, not the sidecar's uid {me}"
    if st.st_mode & 0o077:
        return f"{directory} has group or other permission bits ({stat.filemode(st.st_mode)})"
    if test_mode:
        return None
    return parents_problem(directory, lstat=lstat, realpath=realpath)


def parents_problem(
    directory: Path,
    *,
    lstat: Callable[[Path], os.stat_result] = os.lstat,
    realpath: Callable[[str], str] = os.path.realpath,
) -> str | None:
    """None if every parent of `directory`, along its real path, is root's and not group or
    other writable (a sticky bit excepted), else what is wrong. `directory` itself need not
    exist: `init_state` runs this before it creates anything (#260 F12-B)."""
    real = Path(realpath(str(directory.parent)))
    for parent in (real, *real.parents):
        st = lstat(parent)
        if st.st_uid != 0:
            return f"{parent} is owned by uid {st.st_uid}, not root"
        if st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
            return f"{parent} is group or other writable ({stat.filemode(st.st_mode)})"
    return None


class Absent(Enum):
    """`directory_problem`'s result for a directory gone by the time it is looked up."""

    GONE = "gone"


GONE = Absent.GONE


def directory_problem(
    directory: Path,
    test_mode: bool,
    *,
    platform: str = sys.platform,
    lstat: Callable[[Path], os.stat_result] = os.lstat,
    euid: int | None = None,
) -> str | Absent | None:
    """`check_ownership` on POSIX, with an `OSError` as the problem; None on Windows. Run by
    the startup read and before every write the switch makes (#237 F1), so a directory the
    startup refuses is never written to and the switch never reports a recovery the next
    start would undo.

    A directory (or a parent) gone when the check looks it up is `GONE`, not a problem
    (#243 F17): absence is absence at whichever lookup sees it, so a directory removed
    between `directory_missing` and this check is treated as `directory_missing` would."""
    if platform == "win32":
        return None
    try:
        return check_ownership(directory, test_mode, lstat=lstat, euid=euid)
    except FileNotFoundError:
        return GONE
    except OSError as e:
        return f"cannot check {directory}: {e}"


def _read_upto(fd: int, limit: int, read: Callable[[int, int], bytes] | None = None) -> bytes:
    """Up to `limit` bytes from `fd`, reading until EOF or the limit: one `os.read` may
    return fewer bytes than asked for without being at the end (#243 F5)."""
    read = os.read if read is None else read
    chunks: list[bytes] = []
    got = 0
    while got < limit:
        chunk = read(fd, limit - got)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def _identity(s: os.stat_result) -> tuple[int, int, int, int, int]:
    """What changes when a file is replaced, rewritten in place or has its metadata changed:
    its inode, size, and modification and change times (#243 F10)."""
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def landed_problem(directory: Path, data: bytes, test_mode: bool) -> str | None:
    """After a write, on POSIX: None if the directory the path names passes the ownership
    check and its state file holds exactly `data`, else what is wrong (#243 F1).

    The directory is opened once, without following a symlink, and everything is judged
    through that handle: its owner and mode come from `fstat`, the file is read relative to
    it (on to EOF, #243 F5), and the path is then looked up again to confirm it still names
    the same directory, which must still pass the ownership check as it is then (#243 F1),
    and the state file's name must still be the file read, unchanged (#243 F10).
    So a directory replaced while the write was under way (the write landing in the old
    one, or in the new one and the old one put back) is caught, not just a mode change: what
    is reported as written is what the next start would read."""
    # POSIX only (the switch never calls it on Windows), so read the flags with getattr.
    nofollow = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags = os.O_RDONLY | nofollow | getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(directory, flags)
    except OSError as e:
        return f"cannot open {directory}: {e}"
    try:
        held = os.fstat(dfd)
        problem = check_ownership(
            directory, test_mode, lstat=lambda p: held if p == directory else os.lstat(p)
        )
        if problem is not None:
            return problem
        try:
            ffd = os.open(FILE_NAME, os.O_RDONLY | nofollow, dir_fd=dfd)
        except OSError as e:
            return f"cannot open {directory / FILE_NAME}: {e}"
        try:
            read = os.fstat(ffd)
            if not stat.S_ISREG(read.st_mode):
                return f"{directory / FILE_NAME} is not a regular file"
            got = _read_upto(ffd, len(data) + 1)
        finally:
            os.close(ffd)
        if got != data:
            return f"{directory / FILE_NAME} does not hold what was written"
        # The final check (#243 F1, second round): the path must still name the directory
        # read through, and that directory must still pass the ownership check as it is
        # now, so an owner or mode changed while the file was read is refused too.
        now = os.lstat(directory)
        if (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino):
            return f"{directory} was replaced during the write"
        # And the name must still be the file read, unchanged (#243 F10): a file restored,
        # removed, or rewritten so its size or timestamps change, during the read-back, is
        # what the next start would read. (A same-size rewrite within one timestamp tick
        # is not seen: the residual window, as for any change after the check.)
        try:
            named = os.stat(FILE_NAME, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return f"{directory / FILE_NAME} was removed during the read-back"
        if _identity(named) != _identity(read):
            return f"{directory / FILE_NAME} was changed during the read-back"
        return check_ownership(
            directory, test_mode, lstat=lambda p: now if p == directory else os.lstat(p)
        )
    except OSError as e:
        return f"cannot check {directory}: {e}"
    finally:
        os.close(dfd)


def directory_missing(directory: Path) -> bool | str:
    """True if `directory` does not exist, False if it does, else why it can't be looked up
    (#243 F2). `os.path.lexists` says False for a parent that denies traversal too, which
    would take a directory that can't be checked for a missing one. Always the real
    `os.lstat`: `load`'s `lstat` seam is the ownership check's, and existence is looked up
    on the real disk."""
    try:
        os.lstat(directory)
    except FileNotFoundError:
        return True
    except OSError as e:
        return f"cannot check {directory}: {e}"
    return False


def load(
    directory: Path,
    *,
    test_mode: bool = False,
    platform: str = sys.platform,
    lstat: Callable[[Path], os.stat_result] = os.lstat,
    euid: int | None = None,
) -> AdminState | Lost:
    """The persisted state, or `Lost` (REQ-19a: a missing directory or file, or a file that
    can't be read or parsed). A failed ownership check is `state file unreadable`, logged at
    `ERROR` naming the path and the bit (TD §2.1)."""
    missing = directory_missing(directory)
    problem = (
        missing
        if isinstance(missing, str)
        else GONE
        if missing
        else directory_problem(directory, test_mode, platform=platform, lstat=lstat, euid=euid)
    )
    if problem is GONE:
        return Lost(MISSING, f"{directory} does not exist")
    if problem:
        log.error("state directory refused: %s", problem)
        return Lost(UNREADABLE, problem)
    path = directory / FILE_NAME
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return Lost(MISSING, f"{path} does not exist")
    except OSError as e:
        return Lost(UNREADABLE, f"cannot read {path}: {e}")
    try:
        return decode(data)
    except ValueError as e:
        return Lost(UNREADABLE, f"{path}: {e}")


# --- init-state ----------------------------------------------------------------------------


def init_state(
    directory: Path,
    *,
    test_mode: bool = False,
    fs: Fs = REAL_FS,
    platform: str = sys.platform,
) -> InitResult:
    """`seriatim-node init-state` (REQ-19a): an online state with a new epoch. A valid file
    is left unchanged; an unreadable one is never overwritten. Creates the directory (0700)
    if it is missing; an existing one owned by this account is set to 0700, since an install
    step or a container volume makes it with the default umask (TD-slice-4c §2.1, S4c-1).
    A path that is a symlink or not a directory is refused and left untouched (POSIX).
    On POSIX it then runs the startup's ownership check, so it never reports success on a
    directory the sidecar would refuse. It is an install step: run it while the sidecar is
    stopped, since a write the sidecar makes between its check and its write is replaced."""
    if platform != "win32":
        # Judge what init-state cannot repair itself (the parent chain, another account's
        # directory) before anything is created, so a refused installation leaves no online
        # state behind for a rerun to inherit (#260 F12-B).
        try:
            early = None if test_mode else parents_problem(directory)
            if early is None and fs.exists(directory):
                st = os.lstat(directory)
                if stat.S_ISDIR(st.st_mode) and st.st_uid != os.geteuid():  # type: ignore[attr-defined,unused-ignore]
                    early = f"{directory} is owned by uid {st.st_uid}, not the sidecar's"
        except OSError as e:
            early = f"cannot check {directory}: {e}"
        if early:
            return InitResult("failed", f"the sidecar would refuse it: {early}")
    result = _init_state(directory, fs=fs, platform=platform)
    if result.outcome in ("created", "already") and platform != "win32":
        try:
            problem = check_ownership(directory, test_mode)
        except OSError as e:
            problem = f"cannot check {directory}: {e}"
        if problem:
            return InitResult("failed", f"the sidecar would refuse it: {problem}")
    return result


def _init_state(directory: Path, *, fs: Fs, platform: str) -> InitResult:
    if fs.exists(directory) and platform != "win32":
        try:
            st = os.lstat(directory)
            if not stat.S_ISDIR(st.st_mode):  # a symlink or a file: never chmod or write through it
                return InitResult("failed", f"{directory} is not a directory")
            if st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) != 0o700:  # type: ignore[attr-defined,unused-ignore]
                os.chmod(directory, 0o700)
        except OSError as e:
            return InitResult("failed", f"cannot set {directory}'s mode: {e}")
    path = directory / FILE_NAME
    if fs.exists(path):
        try:
            decode(path.read_bytes())
        except (OSError, ValueError) as e:
            return InitResult("unreadable", f"{path}: {e}")
        return InitResult("already", str(path))
    state = AdminState(
        offline=False, reason=None, since=None, changed_by=None, epoch=new_epoch(), revision=0
    )
    result = write_atomic(directory, state, create_dir=True, fs=fs, platform=platform)
    if isinstance(result, Written):
        return InitResult("created", str(path))
    return InitResult("failed", result.error)
