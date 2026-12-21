"""The admin switch: its commit point, no-op rule, fail-closed start and recovery (SPEC
REQ-19a; TD-slice-4c §2.2). S4c-2b tests `AdminSwitch` directly; the routes, the refusal
step, status and health that use it are S4c-2c's (TD §9)."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest
from fakefs import FaultyFs

from seriatim_node import admin, state
from seriatim_node.admin import AdminSwitch
from seriatim_node.state import AdminState, Lost, RealFs

POSIX = sys.platform != "win32"
T0 = 1_765_368_000.0  # 2025-12-10T12:00:00Z
T0_TEXT = "2025-12-10T12:00:00Z"


@pytest.fixture
def sdir(tmp_path) -> Path:
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    if POSIX:
        os.chmod(d, 0o700)
    return d


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> float:
        self.t += 60
        return self.t


class CountingFs(RealFs):
    def __init__(self) -> None:
        self.opens = 0

    def open_excl(self, path, mode):
        self.opens += 1
        return super().open_excl(path, mode)


def initialised(sdir: Path) -> AdminState:
    assert state.init_state(sdir, test_mode=True).outcome == "created"
    loaded = state.load(sdir, test_mode=True)
    assert isinstance(loaded, AdminState)
    return loaded


def switch(sdir: Path, fs: state.Fs = state.REAL_FS, **kw: object) -> AdminSwitch:
    sw = AdminSwitch(sdir, test_mode=True, fs=fs, wall=Clock(), **kw)  # type: ignore[arg-type]
    sw.start()
    return sw


def on_disk(sdir: Path) -> AdminState:
    loaded = state.load(sdir, test_mode=True)
    assert isinstance(loaded, AdminState)
    return loaded


# --- reads before start --------------------------------------------------------------------


def test_reads_before_start_refuse(sdir):
    sw = AdminSwitch(sdir, test_mode=True)
    assert not sw.started
    with pytest.raises(RuntimeError, match="start"):
        _ = sw.offline
    sw.start()
    assert sw.started


# --- a change, and the no-op rule (AS17) -----------------------------------------------------


@pytest.mark.td("AS17")
def test_offline_then_online_commit_and_persist(sdir):
    first = initialised(sdir)
    sw = switch(sdir)
    assert sw.persisted and not sw.offline

    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.changed and r.error is None
    assert r.state == AdminState(True, "maintenance", r.state.since, "ops", first.epoch, 1)
    assert r.state.since is not None and r.state.since.endswith("Z")
    assert sw.offline and sw.state == r.state == on_disk(sdir)

    r = anyio.run(sw.set_online, "ops2")
    assert r.changed
    assert r.state == AdminState(False, None, r.state.since, "ops2", first.epoch, 2)
    assert not sw.offline and sw.state == on_disk(sdir)


@pytest.mark.td("AS17")
def test_a_repeated_online_writes_nothing(sdir):
    initialised(sdir)
    fs = CountingFs()
    sw = switch(sdir, fs)
    before = sw.state
    for key in ("ops", None, "other"):  # whatever the key
        r = anyio.run(sw.set_online, key)
        assert not r.changed and r.error is None and r.state == before
    assert fs.opens == 0 and on_disk(sdir) == before


@pytest.mark.td("AS17")
def test_a_repeated_offline(sdir):
    initialised(sdir)
    fs = CountingFs()
    sw = switch(sdir, fs)
    first = anyio.run(sw.set_offline, "job A", "ops").state

    same = anyio.run(sw.set_offline, "job A", "ops")  # nothing would change: a no-op
    assert not same.changed and same.state == first and fs.opens == 1

    other = anyio.run(sw.set_offline, "job B", "ops").state  # another reason
    assert (other.reason, other.changed_by, other.since) == ("job B", "ops", first.since)
    assert other.revision == first.revision + 1

    by = anyio.run(sw.set_offline, "job B", "runner").state  # another key
    assert (by.reason, by.changed_by, by.since) == ("job B", "runner", first.since)
    assert by.revision == other.revision + 1

    none = anyio.run(sw.set_offline, None, "runner").state  # no reason is a change too
    assert none.reason is None and none.revision == by.revision + 1
    assert fs.opens == 4 and on_disk(sdir) == none


# --- the commit point's logging (AS33's switch half) ---------------------------------------


@pytest.mark.td("AS33")
def test_each_committed_change_logs_one_warning(sdir, caplog):
    initialised(sdir)
    sw = switch(sdir)
    caplog.set_level(logging.DEBUG, logger="seriatim_node.admin")
    anyio.run(sw.set_offline, "job A", "ops")
    anyio.run(sw.set_offline, "job A", "ops")  # a no-op logs nothing
    anyio.run(sw.set_online, "ops")
    anyio.run(sw.set_online, "ops")
    lines = [r for r in caplog.records if r.name == "seriatim_node.admin"]
    assert [r.levelno for r in lines] == [logging.WARNING, logging.WARNING]
    went, came = (r.getMessage() for r in lines)
    assert "offline=True" in went and "'job A'" in went and "by key ops" in went
    assert "was offline=False reason=None" in went
    assert "offline=False" in came and "was offline=True reason='job A' by key ops" in came


# --- persists across a restart (AS6) ---------------------------------------------------------


@pytest.mark.td("AS6")
def test_offline_survives_a_restart(sdir):
    initialised(sdir)
    sw = switch(sdir)
    went = anyio.run(sw.set_offline, "maintenance", "ops").state
    again = switch(sdir)
    assert again.offline and again.persisted and again.state == went


# --- a failed write (AS7, AS8: the switch's half) -------------------------------------------


@pytest.mark.td("AS7")
# Windows renames with MoveFileExW: a failed move with the temporary file still there.
@pytest.mark.parametrize("step", ["open", "write", "fsync", "replace" if POSIX else "move"])
def test_a_fault_before_the_rename_changes_nothing(sdir, step, caplog):
    initialised(sdir)
    sw = switch(sdir, FaultyFs(step))
    before = sw.state
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error and not r.changed and r.state == before
    assert sw.state == before and sw.persisted and on_disk(sdir) == before
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)


@pytest.mark.td("AS8")
@pytest.mark.skipif(not POSIX, reason="the directory fsync is POSIX's")
def test_a_fault_after_the_rename_publishes_and_a_resend_writes(sdir, caplog):
    initialised(sdir)
    fs = FaultyFs("fsync_dir", times=1)
    sw = switch(sdir, fs)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error and r.changed and r.state.offline
    assert sw.state == r.state and not sw.persisted  # memory takes the new state
    assert on_disk(sdir) == r.state
    assert any(
        rec.levelno == logging.ERROR and "power loss" in rec.getMessage() for rec in caplog.records
    )
    # The audit line names who changed it, though the write may not be durable (REQ-19a).
    assert any(
        rec.levelno == logging.WARNING
        and "offline=True reason='maintenance' by key ops" in rec.getMessage()
        for rec in caplog.records
    )

    fs.calls.clear()
    again = anyio.run(sw.set_offline, "maintenance", "ops")  # the same call, re-sent
    assert again.error is None and again.changed and "fsync_dir" in fs.calls
    assert again.state.revision == r.state.revision + 1 and again.state.since == r.state.since
    assert sw.persisted and on_disk(sdir) == again.state


@pytest.mark.td("AS8")
@pytest.mark.skipif(not POSIX, reason="the directory fsync is POSIX's")
def test_an_online_after_a_fault_after_the_rename_writes_again(sdir):
    initialised(sdir)
    fs = FaultyFs("fsync_dir", times=2)
    sw = switch(sdir, fs)
    anyio.run(sw.set_offline, "maintenance", "ops")
    came = anyio.run(sw.set_online, "ops")
    assert came.error and not sw.offline and not sw.persisted
    fs.calls.clear()
    again = anyio.run(sw.set_online, "ops")  # not a no-op: memory is not persisted
    assert again.changed and again.error is None and "fsync_dir" in fs.calls
    assert sw.persisted and on_disk(sdir) == again.state


@pytest.mark.td("AS8")
def test_windows_move_failing_after_the_rename_publishes_and_a_resend_writes(sdir):
    initialised(sdir)
    fs = FaultyFs("move_after", times=1)
    # win32 skips the POSIX ownership check, so this runs on every OS.
    sw = AdminSwitch(sdir, test_mode=True, fs=fs, platform="win32", wall=Clock())
    sw.start()
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error and r.changed and sw.offline and not sw.persisted
    again = anyio.run(sw.set_offline, "maintenance", "ops")
    assert again.error is None and again.changed and sw.persisted
    assert on_disk(sdir) == again.state


def test_a_bad_reason_is_refused_before_anything_is_written(sdir):
    initialised(sdir)
    fs = CountingFs()
    sw = switch(sdir, fs)
    with pytest.raises(ValueError, match="printable"):
        anyio.run(sw.set_offline, "a\nb", "ops")
    assert fs.opens == 0 and not sw.offline


# --- a fail-closed start (AS10, AS11: the startup half), and recovery (AS16) ------------------


@pytest.mark.td("AS10")
def test_an_unreadable_file_starts_offline(sdir, caplog):
    (sdir / state.FILE_NAME).write_bytes(b"{not json")
    sw = switch(sdir)
    s = sw.state
    assert sw.offline and not sw.persisted
    assert (s.reason, s.changed_by, s.revision) == ("state file unreadable", None, 0)
    assert s.since == "2025-12-10T12:01:00Z"  # the startup time
    assert len(s.epoch) == 32 and s.epoch != state.ZERO_EPOCH
    assert any(
        rec.levelno == logging.ERROR and "state file unreadable" in rec.getMessage()
        for rec in caplog.records
    )


@pytest.mark.td("AS11")
@pytest.mark.parametrize("what", ["file", "directory"])
def test_a_missing_file_or_directory_starts_offline(sdir, what, caplog):
    if what == "directory":
        os.rmdir(sdir)
    sw = switch(sdir)
    assert sw.offline and sw.state.reason == "state file missing" and not sw.persisted
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)


def test_each_fail_closed_start_is_a_new_epoch(sdir):
    assert switch(sdir).state.epoch != switch(sdir).state.epoch


@pytest.mark.td("AS16")
@pytest.mark.parametrize("call", ["online", "offline"])
def test_recovery_writes_revision_1_in_the_new_epoch(sdir, call):
    (sdir / state.FILE_NAME).write_bytes(b"[]")
    sw = switch(sdir)
    epoch = sw.state.epoch
    if call == "online":
        r = anyio.run(sw.set_online, "ops")
        assert not r.state.offline and r.state.reason is None
    else:
        # Even with the same reason and key as the in-memory state: it is not persisted.
        r = anyio.run(sw.set_offline, "state file unreadable", None)
        assert r.state.offline and r.state.since == sw.state.since
    assert r.changed and r.error is None
    assert (r.state.epoch, r.state.revision) == (epoch, 1)
    assert sw.persisted and on_disk(sdir) == r.state


@pytest.mark.td("AS16")
def test_test_mode_recreates_a_missing_directory(tmp_path):
    sdir = tmp_path / "state"
    sw = switch(sdir)
    r = anyio.run(sw.set_online, "ops")
    assert r.error is None and on_disk(sdir) == r.state
    if POSIX:
        assert os.stat(sdir).st_mode & 0o777 == 0o700


@pytest.mark.td("AS16")
def test_production_never_recreates_a_missing_directory(tmp_path):
    sdir = tmp_path / "state"
    sw = AdminSwitch(sdir, test_mode=False, wall=Clock())
    sw.start()
    r = anyio.run(sw.set_online, "ops")
    assert r.error == state.NO_DIRECTORY and not r.changed
    assert sw.offline and not sdir.exists()


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_a_refused_directory_never_gets_a_recovery(sdir, caplog):
    """#237 F1: the startup refuses a directory with group bits, so `online` into it is a
    failed write (500): the node stays offline, unpersisted, and nothing is written."""
    os.chmod(sdir, 0o770)  # nosec B103 # a too-open directory, which the startup must refuse
    sw = switch(sdir)
    assert sw.offline and sw.state.reason == "state file unreadable"
    before = sw.state
    r = anyio.run(sw.set_online, "ops")
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert not r.changed and r.state == before
    assert sw.state == before and sw.offline and not sw.persisted
    assert os.listdir(sdir) == []
    assert any(
        rec.levelno == logging.ERROR and "admin state not changed" in rec.getMessage()
        for rec in caplog.records
    )
    os.chmod(sdir, 0o700)  # put right: the same call now recovers
    r = anyio.run(sw.set_online, "ops")
    assert r.error is None and on_disk(sdir) == r.state


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
@pytest.mark.parametrize("start", ["fail-closed", "online"])
def test_offline_into_a_refused_directory_still_takes_effect(sdir, start, caplog):
    """An emergency `offline` is published in memory, not persisted, and answers with the
    error, as a `FailedAfter` does: the next start reads the refused directory as
    unreadable and starts offline anyway. Nothing is written to it."""
    if start == "online":
        initialised(sdir)
    sw = switch(sdir) if start == "online" else None
    os.chmod(sdir, 0o707)  # nosec B103 # a too-open directory, which the switch must refuse
    if sw is None:
        sw = switch(sdir)
    files = sorted(os.listdir(sdir))
    before = sw.state
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert r.changed and r.state == sw.state
    assert sw.offline and not sw.persisted
    assert (sw.state.reason, sw.state.changed_by) == ("maintenance", "ops")
    # In memory only: a new epoch at revision 0, as a fail-closed start has (#243 F9).
    assert sw.state.epoch != before.epoch and sw.state.revision == 0
    assert sorted(os.listdir(sdir)) == files
    assert "re-send offline before any restart" in r.error
    errors = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.ERROR]
    assert any("in memory only, not persisted" in m for m in errors)
    assert not any("power loss" in m for m in errors)
    os.chmod(sdir, 0o700)
    # Not persisted, so the same call writes once the directory is put right.
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None and sw.persisted and on_disk(sdir) == sw.state


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_a_restart_after_a_memory_only_offline_is_a_new_epoch(sdir):
    """#243 F9: the memory-only `offline` is in a new epoch, so what an ordinary restart
    reads once the directory is put right (the old file, a lower revision of the old epoch)
    is a different epoch, which the gateway reconciles (REQ-42a), not one it ignores."""
    initialised(sdir)
    sw = switch(sdir)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    anyio.run(sw.set_online, "ops")
    persisted = sw.state
    assert sw.persisted and not sw.offline and persisted.revision >= 2
    os.chmod(sdir, 0o707)  # nosec B103 # a too-open directory, which the switch must refuse
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is not None and r.changed and sw.offline and not sw.persisted
    first = sw.state
    assert first.epoch != persisted.epoch and first.revision == 0
    # Re-sent while still refused: another new epoch each time.
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is not None and not sw.persisted
    held = sw.state  # what a status poll shows the gateway
    assert held.epoch not in (first.epoch, persisted.epoch) and held.revision == 0
    os.chmod(sdir, 0o700)  # repaired, then restarted before any re-send
    restarted = switch(sdir)
    assert restarted.state == persisted and restarted.state.epoch != held.epoch
    # Re-sent instead, the offline is written in the memory-only state's epoch.
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None and sw.persisted and on_disk(sdir) == sw.state
    assert (sw.state.epoch, sw.state.revision) == (held.epoch, 1)


class FsyncFailsAndRefuses(RealFs):
    """The directory fsync fails and the directory gets group bits: a `FailedAfter` that
    the second check then refuses (#243 F12)."""

    def __init__(self, sdir: Path) -> None:
        self.sdir, self.armed = sdir, False

    def fsync_dir(self, path):
        if not self.armed:
            return super().fsync_dir(path)
        os.chmod(self.sdir, 0o770)  # nosec B103 # the refusal after the failed fsync
        raise OSError(5, "injected fsync_dir failure")


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="the directory fsync is POSIX's")
def test_a_late_refusal_keeps_the_failed_fsync_error(sdir):
    initialised(sdir)
    fs = FsyncFailsAndRefuses(sdir)
    sw = switch(sdir, fs=fs)
    anyio.run(sw.set_offline, "maintenance", "ops")
    fs.armed = True
    r = anyio.run(sw.set_online, "ops")
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert "the write also failed: " in r.error and "injected fsync_dir failure" in r.error
    assert not r.changed and sw.offline and not sw.persisted


class ChmodDuringWrite(RealFs):
    """Opens the temporary file, then gives the directory group bits: an ownership or mode
    change while the write is under way (#243 F1)."""

    def __init__(self, sdir: Path, armed: bool = True) -> None:
        self.sdir, self.armed = sdir, armed

    def open_excl(self, path, mode):
        fd = super().open_excl(path, mode)
        if self.armed:
            os.chmod(self.sdir, 0o770)  # nosec B103 # the change the second check must catch
        return fd


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_online_is_refused_when_the_directory_changes_during_the_write(sdir, caplog):
    """#243 F1: the check runs again once the file is in place, so `online` is never reported
    for a directory the next start refuses. Memory stays as it was and is no longer
    persisted, so re-sending the same `offline` writes it again rather than being a no-op
    over a file that now says online."""
    initialised(sdir)
    fs = ChmodDuringWrite(sdir, armed=False)
    sw = switch(sdir, fs=fs)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None and sw.persisted  # a persisted offline to start from
    before = sw.state
    fs.armed = True
    r = anyio.run(sw.set_online, "ops")
    fs.armed = False
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert "may now say online" in r.error
    assert not r.changed and r.state == before == sw.state
    assert sw.offline and not sw.persisted
    assert isinstance(state.load(sdir, test_mode=True), Lost)  # the next start: offline
    os.chmod(sdir, 0o700)
    assert not on_disk(sdir).offline  # put right, the file there says online
    r = anyio.run(sw.set_offline, "maintenance", "ops")  # the re-send the error asks for
    assert r.error is None and r.changed and sw.persisted and on_disk(sdir) == sw.state
    assert on_disk(sdir).offline


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_offline_is_memory_only_when_the_directory_changes_during_the_write(sdir):
    initialised(sdir)
    sw = switch(sdir, fs=ChmodDuringWrite(sdir))
    before = sw.state
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is not None and "offline is in memory only" in r.error
    assert r.changed and sw.offline and not sw.persisted
    # The file may hold the offline in the old epoch; memory is a new one (#243 F9).
    assert sw.state.epoch != before.epoch and sw.state.revision == 0


class ChmodAfterMkdir(RealFs):
    def mkdir(self, path, mode):
        super().mkdir(path, mode)
        os.chmod(path, 0o770)  # nosec B103 # a refused directory where a missing one was


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_a_directory_test_mode_creates_is_checked_after_the_write(tmp_path):
    """#243 F1: the missing-directory path is checked too, after `write_atomic` makes it."""
    sdir = tmp_path / "state"
    sw = switch(sdir, fs=ChmodAfterMkdir())
    r = anyio.run(sw.set_online, "ops")
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert not r.changed and sw.offline and not sw.persisted


class CreateWhenLookedUp(RealFs):
    """Creates a refused directory the moment the writer looks for it."""

    def exists(self, path):
        if path.name == "state" and not os.path.lexists(path):
            os.mkdir(path, 0o770)
            os.chmod(path, 0o770)  # nosec B103 # the racing, refused directory
        return super().exists(path)


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_production_looks_a_missing_directory_up_once(tmp_path, monkeypatch):
    """#243 F1: a directory created after the absence check is never written to. Production
    answers a missing directory from its one lookup, without the writer's second one (#243
    F8: the real `os.lstat` is counted, not only the writer's seam)."""
    sdir = tmp_path / "state"
    fs = CreateWhenLookedUp()
    sw = AdminSwitch(sdir, test_mode=False, fs=fs, wall=Clock())
    sw.start()
    # Counts `directory_missing`'s and `landed_problem`'s `os.lstat`, and the seam's
    # `os.path.lexists`, which calls it. `check_ownership` binds `os.lstat` at definition,
    # but on a missing directory it would turn the error into "cannot check", which the
    # `NO_DIRECTORY` assertion refuses; a writer lookup also creates the directory.
    real_lstat = os.lstat
    looked_up: list[str] = []

    def counting_lstat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(sdir):
            looked_up.append(os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", counting_lstat)
    r = anyio.run(sw.set_online, "ops")
    monkeypatch.undo()
    assert r.error == state.NO_DIRECTORY and not r.changed and sw.offline
    assert len(looked_up) == 1
    assert not sdir.exists()


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="POSIX permissions, not as root")
def test_a_directory_that_cannot_be_looked_up_is_refused_not_missing(sdir):
    """#243 F2: a parent denying traversal is not a missing directory. An emergency `offline`
    still takes effect in memory; `online` is refused and changes nothing."""
    initialised(sdir)
    sw = switch(sdir)
    assert not sw.offline
    os.chmod(sdir.parent, 0o600)  # no search permission on the parent
    try:
        loaded = state.load(sdir, test_mode=True)
        assert isinstance(loaded, Lost) and loaded.reason == state.UNREADABLE
        r = anyio.run(sw.set_offline, "maintenance", "ops")
        assert r.error is not None and r.error.startswith("state directory refused: cannot ")
        assert "offline is in memory only" in r.error
        assert r.changed and sw.offline and not sw.persisted
        before = sw.state
        r = anyio.run(sw.set_online, "ops")
        assert r.error is not None and r.error.startswith("state directory refused: cannot ")
        assert not r.changed and sw.state == before
    finally:
        os.chmod(sdir.parent, 0o700)


class AfterTheRename(RealFs):
    """Once the directory is fsynced, moves it away or denies its parent's traversal."""

    def __init__(self, sdir: Path, what: str) -> None:
        self.sdir, self.what = sdir, what

    def fsync_dir(self, path):
        super().fsync_dir(path)
        if self.what == "gone":
            os.rename(self.sdir, self.sdir.with_name("moved"))
        else:
            os.chmod(self.sdir.parent, 0o600)


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="POSIX permissions, not as root")
@pytest.mark.parametrize(
    ("what", "problem"), [("gone", "the directory is gone"), ("denied", "cannot ")]
)
def test_the_second_check_refuses_a_directory_it_cannot_find(sdir, what, problem):
    sw = switch(sdir, fs=AfterTheRename(sdir, what))
    try:
        r = anyio.run(sw.set_online, "ops")
    finally:
        os.chmod(sdir.parent, 0o700)
    assert r.error is not None and r.error.startswith(f"state directory refused: {problem}")
    assert not r.changed and sw.offline and not sw.persisted


class MovedAwayOnOpen(RealFs):
    """Moves the directory away just before the temporary file is opened, so the write
    itself fails on the missing directory (#243 F17, self-review)."""

    def __init__(self, sdir: Path) -> None:
        self.sdir, self.armed = sdir, False

    def open_excl(self, path, mode):
        if self.armed:
            self.armed = False
            os.rename(self.sdir, self.sdir.with_name("moved"))
        return super().open_excl(path, mode)


@pytest.mark.td("AS16")
@pytest.mark.parametrize("when", ["second lookup", "after a failed write", "during the write"])
def test_a_directory_gone_before_the_rename_is_missing_not_refused(sdir, monkeypatch, when):
    """#243 F17: an online node whose directory goes after the first lookup but before the
    rename answers `NO_DIRECTORY` and stays online, as when the first lookup sees it gone;
    never the refusal's memory-only offline in a new epoch. (Test mode: production refuses
    tmp_path's parents at start; the branch is the same in both modes.)"""
    initialised(sdir)
    fs = MovedAwayOnOpen(sdir)
    sw = switch(sdir, fs=fs)
    assert not sw.offline and sw.persisted
    before = sw.state
    looked: list[Path] = []
    if when == "during the write":
        fs.armed = True
    else:
        # The lookup that sees it gone: the pre-write check's (2nd), or the one after a
        # failed write (3rd: the switch's own, its check, then the post-failure one).
        gone_at = 2 if when == "second lookup" else 3

        def missing(directory):
            looked.append(directory)
            return len(looked) >= gone_at

        monkeypatch.setattr(state, "directory_missing", missing)
    if when == "after a failed write":
        monkeypatch.setattr(state, "write_atomic", lambda *a, **k: state.FailedBefore("boom"))
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    monkeypatch.undo()
    assert r.error is not None and r.error.startswith(state.NO_DIRECTORY)
    assert ("the write also failed" in r.error) == (when != "second lookup")
    assert not r.changed and sw.state == before and not sw.offline and sw.persisted
    if when == "during the write":
        assert not sdir.exists() and on_disk(sdir.with_name("moved")) == before
    else:
        assert len(looked) == gone_at and on_disk(sdir) == before


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="the ownership lookup runs on POSIX only")
@pytest.mark.parametrize("when", ["pre-write check", "after a failed write"])
def test_a_directory_gone_at_the_ownership_lookup_is_missing_not_refused(sdir, monkeypatch, when):
    """#243 F17, round 10: `directory_missing` sees the directory, then it goes before the
    ownership check looks it up. That is absence too: `NO_DIRECTORY`, the node stays online,
    never the refusal's memory-only offline in a new epoch."""
    initialised(sdir)
    sw = switch(sdir)
    before = sw.state
    real = state.check_ownership
    calls: list[Path] = []
    gone_at = 1 if when == "pre-write check" else 2

    def vanishing(directory, *a, **k):
        calls.append(directory)
        if len(calls) == gone_at:
            os.rename(sdir, sdir.with_name("moved"))
        return real(directory, *a, **k)

    monkeypatch.setattr(state, "check_ownership", vanishing)
    if when == "after a failed write":
        monkeypatch.setattr(state, "write_atomic", lambda *a, **k: state.FailedBefore("boom"))
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    monkeypatch.undo()
    assert r.error is not None and r.error.startswith(state.NO_DIRECTORY)
    assert ("the write also failed" in r.error) == (when == "after a failed write")
    assert not r.changed and sw.state == before and not sw.offline and sw.persisted
    assert len(calls) == gone_at and on_disk(sdir.with_name("moved")) == before


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="the ownership lookup runs on POSIX only")
def test_load_takes_a_directory_gone_at_the_ownership_lookup_for_missing(sdir, monkeypatch):
    """#243 F17, round 10: the startup read agrees with the switch: gone is `MISSING`."""
    initialised(sdir)

    def gone(*a, **k):
        raise FileNotFoundError(2, "No such file or directory")

    loaded = state.load(sdir, test_mode=True, lstat=gone)
    assert isinstance(loaded, Lost) and loaded.reason == state.MISSING


class ReplaceTheDirectory(RealFs):
    """Swaps a valid 0700 directory in at the path while the write is under way (#243 F1,
    round 3). `after`: once the file is renamed into place, the directory is moved away and
    a fresh one holding the old file takes its place. `around`: a fresh directory is put
    at the path before the write and the original put back after it."""

    def __init__(self, sdir: Path, how: str) -> None:
        self.sdir, self.how, self.armed = sdir, how, False
        self.aside = sdir.with_name("aside")
        self.old = b""

    def exists(self, path):
        if self.armed and self.how == "around" and path == self.sdir:
            os.rename(self.sdir, self.aside)
            os.mkdir(self.sdir, 0o700)
        return super().exists(path)

    def open_excl(self, path, mode):
        if self.armed and self.how == "after":
            self.old = (self.sdir / state.FILE_NAME).read_bytes()
        return super().open_excl(path, mode)

    def fsync_dir(self, path):
        super().fsync_dir(path)
        if not self.armed:
            return
        self.armed = False
        os.rename(self.sdir, self.sdir.with_name("written"))
        if self.how == "after":
            os.mkdir(self.sdir, 0o700)
            (self.sdir / state.FILE_NAME).write_bytes(self.old)
        else:
            os.rename(self.aside, self.sdir)


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
@pytest.mark.parametrize("how", ["after", "around"])
def test_offline_is_memory_only_when_the_directory_is_replaced_during_the_write(sdir, how):
    initialised(sdir)
    fs = ReplaceTheDirectory(sdir, how)
    sw = switch(sdir, fs=fs)
    fs.armed = True
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert "offline is in memory only" in r.error
    assert r.changed and sw.offline and not sw.persisted
    assert not on_disk(sdir).offline  # what the next start reads: hence the re-send


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
@pytest.mark.parametrize("how", ["after", "around"])
def test_online_is_refused_when_the_directory_is_replaced_during_the_write(sdir, how):
    """#243 F1 (round 3): the directory at the path passes the ownership check, but it is
    not the one the write went into, and its file still says offline. The second check
    reads the file through the directory it judged, so `online` is refused."""
    initialised(sdir)
    fs = ReplaceTheDirectory(sdir, how)
    sw = switch(sdir, fs=fs)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None and sw.persisted
    before = sw.state
    fs.armed = True
    r = anyio.run(sw.set_online, "ops")
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert "may now say online" in r.error
    assert not r.changed and sw.state == before and sw.offline and not sw.persisted
    assert on_disk(sdir).offline  # what the next start reads


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_online_is_refused_when_the_mode_changes_during_the_final_check(sdir, monkeypatch):
    """#243 F1 (round 4): the directory gets group bits while the written file is read back.
    The final check judges the directory as it is then, so `online` is refused, as the next
    start would refuse it."""
    initialised(sdir)
    sw = switch(sdir)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None and sw.persisted
    before = sw.state
    real = state._read_upto

    def chmod_then_read(fd, limit):
        os.chmod(sdir, 0o750)  # nosec B103 # the mode change the final check must catch
        return real(fd, limit)

    monkeypatch.setattr(state, "_read_upto", chmod_then_read)
    r = anyio.run(sw.set_online, "ops")
    monkeypatch.undo()
    assert r.error is not None and "group or other permission bits" in r.error
    assert not r.changed and sw.state == before and sw.offline and not sw.persisted
    assert isinstance(state.load(sdir, test_mode=True), Lost)  # the next start: offline too


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
@pytest.mark.parametrize("how", ["restored", "rewritten", "removed"])
def test_online_is_refused_when_the_file_changes_during_the_read_back(sdir, monkeypatch, how):
    """#243 F10: the directory stays in place, but its state file is restored (renamed over),
    rewritten in place or removed while the written file is read back. The final check
    compares the name with the file read, so `online` is refused: the next start would read
    the old offline, or start offline for a missing file."""
    initialised(sdir)
    sw = switch(sdir)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None and sw.persisted
    before = sw.state
    target = sdir / state.FILE_NAME
    old = target.read_bytes()
    real = state._read_upto

    def change_then_read(fd, limit):
        got = real(fd, limit)
        if how == "restored":
            aside = sdir / "restore.tmp"
            aside.write_bytes(old)
            os.replace(aside, target)
        elif how == "rewritten":
            target.write_bytes(old)
        else:
            target.unlink()
        return got

    monkeypatch.setattr(state, "_read_upto", change_then_read)
    r = anyio.run(sw.set_online, "ops")
    monkeypatch.undo()
    assert r.error is not None and r.error.startswith("state directory refused: ")
    assert "during the read-back" in r.error
    assert not r.changed and sw.state == before and sw.offline and not sw.persisted
    loaded = state.load(sdir, test_mode=True)
    assert isinstance(loaded, Lost) if how == "removed" else loaded == before


class RefuseThenFailOpen(RealFs):
    """The directory gets group bits after the first check, and the temporary file can't be
    opened: a write that fails before the rename, into a directory now refused (#243 F4)."""

    def __init__(self, sdir: Path, refuse: bool) -> None:
        self.sdir, self.refuse, self.armed = sdir, refuse, False

    def open_excl(self, path, mode):
        if not self.armed:
            return super().open_excl(path, mode)
        if self.refuse:
            os.chmod(self.sdir, 0o770)  # nosec B103 # refused after the first check
        raise OSError(5, "injected open failure")


@pytest.mark.td("AS16")
@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
@pytest.mark.parametrize("refuse", [True, False])
def test_offline_after_a_failed_write_into_a_newly_refused_directory(sdir, refuse):
    """#243 F4: a write that fails before the rename is checked against the directory
    again. Refused by then, an emergency `offline` still takes effect in memory; in a
    directory that still passes, the ordinary failure leaves the node as it was."""
    initialised(sdir)
    fs = RefuseThenFailOpen(sdir, refuse)
    sw = switch(sdir, fs=fs)
    anyio.run(sw.set_online, "ops")
    assert not sw.offline
    fs.armed = True
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is not None
    if refuse:
        assert r.error.startswith("state directory refused: ")
        assert "offline is in memory only" in r.error
        assert "the write also failed: " in r.error and "injected open failure" in r.error
        assert r.changed and sw.offline and not sw.persisted
    else:
        assert "injected open failure" in r.error
        assert not r.changed and not sw.offline
    os.chmod(sdir, 0o700)
    assert not on_disk(sdir).offline  # nothing was written either way


@pytest.mark.td("AS16")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_a_short_read_of_the_written_file_is_not_a_refusal(sdir, monkeypatch):
    """#243 F5: one `os.read` may return fewer bytes than asked for. The final check reads
    on to EOF (or its bound), so an intact file is never taken for a wrong one."""
    initialised(sdir)
    sw = switch(sdir)
    r = anyio.run(sw.set_offline, "maintenance", "ops")
    assert r.error is None
    real_read = os.read
    sizes: list[int] = []

    def short_read(fd, n):
        sizes.append(n)
        return real_read(fd, min(n, 15))

    monkeypatch.setattr(os, "read", short_read)
    r = anyio.run(sw.set_online, "ops")
    monkeypatch.undo()
    assert r.error is None and r.changed and not sw.offline and sw.persisted
    assert len(sizes) > 1 and on_disk(sdir) == sw.state


def test_read_upto_reads_on_to_eof_or_the_limit():
    parts = [b"abc", b"de", b"", b"never"]
    asked: list[int] = []

    def read(fd, n):
        asked.append(n)
        return parts.pop(0)

    assert state._read_upto(0, 10, read) == b"abcde"
    assert asked == [10, 7, 5]
    assert state._read_upto(0, 4, lambda fd, n: b"x" * n) == b"xxxx"
    assert state._read_upto(0, 4, lambda fd, n: b"xy") == b"xyxy"


@pytest.mark.skipif(not POSIX, reason="POSIX only")
def test_landed_problem_judges_the_file_through_the_directory(sdir, monkeypatch):
    initialised(sdir)
    data = (sdir / state.FILE_NAME).read_bytes()
    assert state.landed_problem(sdir, data, True) is None
    assert "does not hold what was written" in str(state.landed_problem(sdir, data + b" ", True))
    assert state.landed_problem(sdir / "nope", data, True).startswith("cannot open ")  # type: ignore[union-attr]
    os.chmod(sdir, 0o750)  # nosec B103 # a too-open directory, which the landed check must refuse
    assert "group or other permission bits" in str(state.landed_problem(sdir, data, True))
    os.chmod(sdir, 0o700)
    other = sdir.with_name("other")
    other.mkdir(mode=0o700)
    real_lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda p: real_lstat(other if p == sdir else p))
    assert "was replaced during the write" in str(state.landed_problem(sdir, data, True))
    # The directory's owner and mode come from the handle, not the path: a path lookup
    # that reports a valid 0700 directory doesn't hide the opened one's group bits.
    good = real_lstat(sdir)
    os.chmod(sdir, 0o750)  # nosec B103 # group bits the opened handle must still show
    monkeypatch.setattr(os, "lstat", lambda p: good if p == sdir else real_lstat(p))
    assert "group or other permission bits" in str(state.landed_problem(sdir, data, True))
    os.chmod(sdir, 0o700)
    monkeypatch.setattr(os, "lstat", real_lstat)

    def no_read(fd, n):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "read", no_read)
    assert str(state.landed_problem(sdir, data, True)).startswith("cannot check ")
    monkeypatch.undo()
    (sdir / state.FILE_NAME).unlink()
    (sdir / state.FILE_NAME).mkdir()
    assert "is not a regular file" in str(state.landed_problem(sdir, data, True))
    os.rmdir(sdir / state.FILE_NAME)
    os.symlink(other, sdir / state.FILE_NAME)
    assert str(state.landed_problem(sdir, data, True)).startswith("cannot open ")


def test_stale_temporary_files_are_removed_after_a_good_read(sdir):
    initialised(sdir)
    stale = sdir / f"{state.FILE_NAME}.1.deadbeef.tmp"
    stale.write_bytes(b"x")
    switch(sdir)
    assert not stale.exists()


def test_stale_temporary_files_are_left_when_the_read_fails(sdir):
    (sdir / state.FILE_NAME).write_bytes(b"[]")
    stale = sdir / f"{state.FILE_NAME}.1.deadbeef.tmp"
    stale.write_bytes(b"x")
    switch(sdir)
    assert stale.exists()


# --- a crash between persisting and publishing (AS15) ----------------------------------------


class Crash(BaseException):
    pass


class CrashAfterPersist(AdminSwitch):
    def _write(self, new):
        result = super()._write(new)
        raise Crash(result)


@pytest.mark.td("AS15")
def test_a_crash_between_persisting_and_publishing(sdir):
    initialised(sdir)
    sw = CrashAfterPersist(sdir, test_mode=True, wall=Clock())
    sw.start()
    with pytest.raises(Crash):
        anyio.run(sw.set_offline, "maintenance", "ops")
    assert not sw.offline  # never published
    nxt = switch(sdir)  # the next process
    assert nxt.offline and nxt.state.reason == "maintenance" and nxt.state.revision == 1


# --- cancellation (AS14) ---------------------------------------------------------------------


class BlockingFs(RealFs):
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def fsync(self, fd):
        self.entered.set()
        assert self.release.wait(10)
        super().fsync(fd)


@pytest.mark.td("AS14")
def test_a_cancelled_call_still_commits(sdir):
    initialised(sdir)
    fs = BlockingFs()
    sw = switch(sdir, fs)
    outcome: list[str] = []

    async def main() -> None:
        scope = anyio.CancelScope()

        async def call() -> None:
            with scope:
                await sw.set_offline("maintenance", "ops")
                outcome.append("returned")
            if scope.cancelled_caught:
                outcome.append("cancelled")

        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            while not fs.entered.is_set():
                await anyio.sleep(0.01)
            scope.cancel()
            await anyio.sleep(0.05)
            assert not sw.offline  # still inside the write: not yet published
            fs.release.set()
        # Before any restart, the live process's published state equals the file.
        assert sw.offline and sw.state == on_disk(sdir)
        assert not sw._lock.locked()
        assert (await sw.set_online("ops")).changed  # the lock is free

    anyio.run(main)
    # The shield delivers the cancellation only after the publish; with no checkpoint after
    # it, the call returns. Without the anyio shield, the scope's cancellation reaches the
    # task as a plain `CancelledError` that `_to_completion` raises again after the publish;
    # the scope can't tell it is its own, so it escapes `call` and neither outcome is recorded.
    assert outcome in (["returned"], ["cancelled"])


@pytest.mark.td("AS14")
def test_a_task_cancelled_directly_still_commits_under_the_lock(sdir):
    """A server shutting down cancels the request's task with asyncio's `Task.cancel()`,
    which anyio's shield does not stop (#232 F1), and may do it more than once."""
    initialised(sdir)
    fs = BlockingFs()
    sw = switch(sdir, fs)

    async def main() -> None:
        task = asyncio.create_task(sw.set_offline("maintenance", "ops"))
        while not fs.entered.is_set():
            await asyncio.sleep(0.01)
        for i in range(3):
            task.cancel(f"shutdown {i}")
            await asyncio.sleep(0.02)
        # Still inside the write: not yet published, and the lock is still held.
        assert not task.done()
        assert not sw.offline and sw._lock.locked()
        fs.release.set()
        with pytest.raises(asyncio.CancelledError, match="^shutdown 0$"):
            await task
        # The cancellation is raised only after the publish, then the lock unwinds.
        assert sw.offline and sw.persisted and sw.state == on_disk(sdir)
        assert sw.state.reason == "maintenance" and sw.state.changed_by == "ops"
        assert not sw._lock.locked()
        assert (await sw.set_online("ops")).changed  # the lock is free

    asyncio.run(main())


def test_a_failed_write_after_a_direct_cancel_raises_its_own_error():
    """`_to_completion` raises the work's own exception, not a pending cancellation."""

    async def main() -> None:
        started = asyncio.Event()
        go = asyncio.Event()

        async def boom() -> None:
            started.set()
            await go.wait()
            raise OSError("disk")

        task = asyncio.create_task(admin._to_completion(boom()))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and task.cancelling() == 1  # the cancel reached the wait
        go.set()
        with pytest.raises(OSError, match="disk"):
            await task

    asyncio.run(main())


# --- concurrent calls (AS4) ------------------------------------------------------------------


class JitterFs(RealFs):
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng

    def fsync(self, fd):
        time.sleep(self.rng.random() * 0.002)
        super().fsync(fd)


@pytest.mark.td("AS4")
@pytest.mark.parametrize("seed", range(50))
def test_concurrent_offline_and_online_agree(sdir, seed):
    initialised(sdir)
    rng = random.Random(seed)
    sw = switch(sdir, JitterFs(rng))
    calls = [rng.choice(["offline", "online"]) for _ in range(8)]
    committed: list[AdminState] = []

    async def one(i: int, what: str) -> None:
        await anyio.sleep(rng.random() * 0.002)
        if what == "offline":
            r = await sw.set_offline(f"job {i % 3}", "ops")
        else:
            r = await sw.set_online("ops")
        assert r.error is None
        if r.changed:
            committed.append(r.state)

    async def main() -> None:
        async with anyio.create_task_group() as tg:
            for i, what in enumerate(calls):
                tg.start_soon(one, i, what)

    anyio.run(main)
    assert sw.state == on_disk(sdir)
    assert sw.state.revision == len(committed)
    if committed:
        assert committed[-1] == sw.state  # the last to commit is what both hold
        assert [s.revision for s in committed] == list(range(1, len(committed) + 1))


# --- the reason rule (REQ-19a; the route's 400s are AS20, S4c-2c) ---------------------------


@pytest.mark.parametrize(
    "reason",
    [None, "r" * 200, "a", "café", "naïve ✓ €", "job-42: render (video)"],
)
def test_acceptable_reasons(reason):
    assert state.reason_problem(reason) is None


@pytest.mark.parametrize(
    "reason",
    ["", "r" * 201, "a\x07b", "a\nb", "a\u00a0b", "a\u200bb", "a\ud800", 3, [], {}],
)
def test_unacceptable_reasons(reason):
    assert state.reason_problem(reason)


def test_an_accepted_non_ascii_reason_round_trips(sdir):
    initialised(sdir)
    sw = switch(sdir)
    r = anyio.run(sw.set_offline, "naïve ✓ €", "ops")
    assert on_disk(sdir) == r.state and switch(sdir).state.reason == "naïve ✓ €"


def test_lost_is_never_published_as_persisted(sdir):
    sw = AdminSwitch(sdir, test_mode=True, load=lambda *a, **k: Lost("state file missing", "x"))
    sw.start()
    assert sw.offline and not sw.persisted
