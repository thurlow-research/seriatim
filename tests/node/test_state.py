"""TD-slice-4c §8, S4c-1's IDs: `state.py`'s file, its atomic and durable write, the
fail-closed read, `init-state`, and the state-directory part of AS34 (§9).

AS9–AS11 test `state.load`'s result here (`Lost` and its reason); S4c-2 adds their startup
half (the node starts offline in a new epoch, the `ERROR`) to the same tests (§9).
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fakefs import FaultyFs

from seriatim_node import app, state
from seriatim_node.config import ConfigError, load_settings
from seriatim_node.state import (
    AdminState,
    FailedAfter,
    FailedBefore,
    Lost,
    Written,
)

P = "SERIATIM_NODE_"
POSIX = sys.platform != "win32"

ONLINE = AdminState(
    offline=False, reason=None, since=None, changed_by=None, epoch="a" * 32, revision=0
)
OFFLINE = AdminState(
    offline=True,
    reason="maintenance",
    since="2026-12-10T12:00:00Z",
    changed_by="ops",
    epoch="a" * 32,
    revision=1,
)


@pytest.fixture
def sdir(tmp_path) -> Path:
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    if POSIX:
        os.chmod(d, 0o700)
    return d


def read(d: Path) -> AdminState | Lost:
    return state.load(d, test_mode=True)


def tmp_files(d: Path) -> list[str]:
    return sorted(n for n in os.listdir(d) if n.endswith(".tmp"))


# --- the format ----------------------------------------------------------------------------


def test_round_trip_and_format_key(sdir):
    assert isinstance(state.write_atomic(sdir, OFFLINE), Written)
    doc = json.loads((sdir / state.FILE_NAME).read_text())
    assert doc == {"format": 1, **OFFLINE.__dict__}
    assert read(sdir) == OFFLINE
    assert tmp_files(sdir) == []


def test_new_epoch_is_32_hex_and_never_zero(monkeypatch):
    values = iter(["0" * 32, "b" * 32])
    monkeypatch.setattr(state.secrets, "token_hex", lambda n: next(values))
    assert state.new_epoch() == "b" * 32
    monkeypatch.undo()
    epochs = {state.new_epoch() for _ in range(20)}
    assert len(epochs) == 20
    assert all(len(e) == 32 and e == e.lower() and int(e, 16) >= 0 for e in epochs)


@pytest.mark.parametrize(
    ("platform", "env", "expected"),
    [
        ("linux", {}, Path("/var/lib/seriatim")),
        ("darwin", {}, Path("/Library/Application Support/seriatim/state")),
        ("win32", {"ProgramData": r"D:\PD"}, Path(r"D:\PD") / "seriatim" / "state"),
        ("win32", {}, Path(r"C:\ProgramData") / "seriatim" / "state"),
    ],
)
def test_default_state_dir_per_os(platform, env, expected):
    assert state.default_state_dir(platform, env) == expected


# --- AS7: a fault before the rename ------------------------------------------------------


@pytest.mark.td("AS7")
@pytest.mark.parametrize("step", ["open", "write", "fsync", "replace"])
@pytest.mark.parametrize("first", [True, False], ids=["first-write", "replacement"])
def test_fault_before_the_rename_changes_nothing(sdir, step, first):
    if not first:
        assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    before = read(sdir)
    result = state.write_atomic(sdir, OFFLINE, fs=FaultyFs(step), platform="linux")
    assert isinstance(result, FailedBefore)
    assert f"injected {step} failure" in result.error
    assert read(sdir) == before
    if first:
        assert isinstance(before, Lost)
        assert not (sdir / state.FILE_NAME).exists()
    assert tmp_files(sdir) == []


@pytest.mark.td("AS7")
@pytest.mark.parametrize("first", [True, False], ids=["first-write", "replacement"])
def test_windows_move_failing_with_the_temporary_file_present_is_before(sdir, first):
    if not first:
        assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    before = read(sdir)
    sleeps: list[float] = []
    fs = FaultyFs("move", winerror=32)  # a sharing violation, every time
    result = state.write_atomic(sdir, OFFLINE, fs=fs, platform="win32", sleep=sleeps.append)
    assert isinstance(result, FailedBefore)
    assert fs.calls.count("move") == 1 + state.MOVE_RETRIES
    assert sleeps == [state.MOVE_RETRY_S] * state.MOVE_RETRIES
    assert read(sdir) == before
    assert tmp_files(sdir) == []


def test_windows_move_retries_then_succeeds(sdir):
    sleeps: list[float] = []
    fs = FaultyFs("move", winerror=5, times=2)  # access denied twice (a scanner)
    result = state.write_atomic(sdir, OFFLINE, fs=fs, platform="win32", sleep=sleeps.append)
    assert isinstance(result, Written)
    assert fs.calls.count("move") == 3
    assert sleeps == [state.MOVE_RETRY_S] * 2
    assert read(sdir) == OFFLINE
    assert tmp_files(sdir) == []


def test_windows_move_other_error_is_not_retried(sdir):
    sleeps: list[float] = []
    fs = FaultyFs("move")  # no winerror: not a sharing or access error
    result = state.write_atomic(sdir, OFFLINE, fs=fs, platform="win32", sleep=sleeps.append)
    assert isinstance(result, FailedBefore)
    assert fs.calls.count("move") == 1
    assert sleeps == []


# --- AS8: a fault after the rename ---------------------------------------------------------


@pytest.mark.td("AS8")
@pytest.mark.parametrize("first", [True, False], ids=["first-write", "replacement"])
@pytest.mark.parametrize(
    ("platform", "step"), [("linux", "fsync_dir"), ("win32", "move_after")], ids=["posix", "win"]
)
def test_fault_after_the_rename(sdir, first, platform, step):
    if platform == "linux" and not POSIX:
        pytest.skip("a directory fsync is POSIX's; Windows refuses to open a directory")
    if not first:
        assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    result = state.write_atomic(sdir, OFFLINE, fs=FaultyFs(step), platform=platform)
    assert isinstance(result, FailedAfter)
    assert read(sdir) == OFFLINE  # the rename happened
    assert tmp_files(sdir) == []
    # Re-sent, the same write goes through again (it fsyncs this time).
    fs = FaultyFs("none")
    assert isinstance(state.write_atomic(sdir, OFFLINE, fs=fs, platform=platform), Written)
    assert "fsync" in fs.calls
    assert read(sdir) == OFFLINE


# --- AS9: a kill during the write --------------------------------------------------------

KILLER = """
import os, sys
from pathlib import Path
from seriatim_node import state

class Killed(state.RealFs):
    def replace(self, src, dst):
        os._exit(9)  # killed after the temporary file's fsync, before the rename
    move_file_ex = replace

new = state.AdminState(True, "killed", "2026-12-10T00:00:00Z", None, "c" * 32, 5)
state.write_atomic(Path(sys.argv[1]), new, fs=Killed())
"""


@pytest.mark.td("AS9")
def test_a_kill_during_the_write_leaves_the_old_state(sdir, tmp_path):
    assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    script = tmp_path / "killer.py"
    script.write_text(KILLER)
    done = subprocess.run(  # noqa: S603 - our own script, with this interpreter
        [sys.executable, str(script), str(sdir)], capture_output=True, timeout=60
    )
    assert done.returncode == 9, done.stderr
    left = tmp_files(sdir)
    assert len(left) == 1  # the kill left its temporary file
    assert read(sdir) == ONLINE
    assert [p.name for p in state.remove_stale(sdir)] == left
    assert tmp_files(sdir) == []
    assert read(sdir) == ONLINE


def test_remove_stale_leaves_other_files(sdir):
    (sdir / "node-state.json.1.ab.tmp").write_text("x")
    (sdir / "other.tmp").write_text("x")
    assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    assert [p.name for p in state.remove_stale(sdir)] == ["node-state.json.1.ab.tmp"]
    assert sorted(os.listdir(sdir)) == ["node-state.json", "other.tmp"]
    assert state.remove_stale(sdir / "missing") == []


# --- AS10, AS11: unreadable and missing --------------------------------------------------


def _doc(**change: object) -> dict[str, object]:
    return {"format": 1, **OFFLINE.__dict__, **change}


UNREADABLE_CASES = {
    "bad-json": b"{not json",
    "not-utf8": b"\xff\xfe",
    "not-an-object": b"[]",
    "extra-key": json.dumps(_doc(extra=1)).encode(),
    "missing-key": json.dumps({k: v for k, v in _doc().items() if k != "since"}).encode(),
    "wrong-format": json.dumps(_doc(format=2)).encode(),
    "format-bool": json.dumps(_doc(format=True)).encode(),
    "offline-string": json.dumps(_doc(offline="true")).encode(),
    "reason-number": json.dumps(_doc(reason=3)).encode(),
    "since-number": json.dumps(_doc(since=3)).encode(),
    # A `since` the contract's `date-time` refuses (#237 F3), or not in UTC.
    "since-words": json.dumps(_doc(since="yesterday")).encode(),
    "since-no-zone": json.dumps(_doc(since="2026-12-11T06:45:00")).encode(),
    "since-offset": json.dumps(_doc(since="2026-12-11T06:45:00+00:00")).encode(),
    "since-no-date": json.dumps(_doc(since="06:45:00Z")).encode(),
    "since-not-a-day": json.dumps(_doc(since="2026-02-30T06:45:00Z")).encode(),
    "since-hour-24": json.dumps(_doc(since="2026-12-11T24:00:00Z")).encode(),
    "since-newline": json.dumps(_doc(since="2026-12-11T06:45:00Z\n")).encode(),
    "since-arabic-digits": json.dumps(_doc(since="\u0662026-12-11T06:45:00Z")).encode(),
    "changed-by-list": json.dumps(_doc(changed_by=[])).encode(),
    "zero-epoch": json.dumps(_doc(epoch="0" * 32)).encode(),
    "upper-epoch": json.dumps(_doc(epoch="A" * 32)).encode(),
    "short-epoch": json.dumps(_doc(epoch="a" * 31)).encode(),
    "epoch-number": json.dumps(_doc(epoch=1)).encode(),
    "negative-revision": json.dumps(_doc(revision=-1)).encode(),
    "bool-revision": json.dumps(_doc(revision=True)).encode(),
    "float-revision": json.dumps(_doc(revision=1.0)).encode(),
    "online-with-reason": json.dumps(_doc(offline=False)).encode(),
    # A lone surrogate status could not encode as UTF-8 (#209, #231), in each string field.
    "reason-lone-surrogate": json.dumps(_doc(reason="a\ud800")).encode(),
    "since-lone-surrogate": json.dumps(_doc(since="\udfff")).encode(),
    "changed-by-lone-surrogate": json.dumps(_doc(changed_by="k\ud800")).encode(),
    # A reason the switch's route would have refused (REQ-19a's reason rule).
    "reason-empty": json.dumps(_doc(reason="")).encode(),
    "reason-too-long": json.dumps(_doc(reason="r" * 201)).encode(),
    "reason-line-break": json.dumps(_doc(reason="a\nb")).encode(),
    "newline-epoch": json.dumps(_doc(epoch="a" * 32 + "\n")).encode(),
    "zero-newline-epoch": json.dumps(_doc(epoch="0" * 32 + "\n")).encode(),
    # Valid whichever copy wins, so only the duplicate check refuses it.
    "duplicate-key": json.dumps(_doc()).encode()[:-1] + b', "revision": 7}',
    # Deeper than the decoder can follow: RecursionError, not ValueError, unless caught.
    "too-deep": b"[" * 100_000 + b"0" + b"]" * 100_000,
    # Past the int-conversion limit: a plain ValueError, not a JSONDecodeError.
    "huge-int": json.dumps(_doc()).encode()[:-1] + b', "x": ' + b"9" * 5000 + b"}",
}


@pytest.mark.td("AS10")
@pytest.mark.parametrize("name", sorted(UNREADABLE_CASES))
def test_an_unreadable_file_is_lost(sdir, name):
    (sdir / state.FILE_NAME).write_bytes(UNREADABLE_CASES[name])
    result = read(sdir)
    assert isinstance(result, Lost)
    assert result.reason == "state file unreadable"
    assert result.detail


@pytest.mark.td("AS10")
@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="POSIX permissions, not as root")
def test_a_file_that_cannot_be_read_is_unreadable(sdir):
    assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    os.chmod(sdir / state.FILE_NAME, 0)
    result = read(sdir)
    assert isinstance(result, Lost) and result.reason == "state file unreadable"


@pytest.mark.td("AS10")
@pytest.mark.parametrize(
    "since", [None, "2026-12-11T06:45:00Z", "2026-12-11T06:45:00.5Z", "2024-02-29T23:59:59Z"]
)
def test_a_since_in_utc_or_null_is_read(sdir, since):
    (sdir / state.FILE_NAME).write_text(json.dumps(_doc(since=since)))
    result = read(sdir)
    assert isinstance(result, AdminState) and result.since == since


def test_directory_problem_is_none_on_windows(tmp_path):
    assert state.directory_problem(tmp_path / "gone", False, platform="win32") is None


@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_directory_problem_names_a_directory_it_cannot_check(tmp_path):
    def denied(path):
        raise PermissionError(13, "Permission denied")

    problem = state.directory_problem(tmp_path, True, platform="linux", lstat=denied)
    assert isinstance(problem, str) and problem.startswith("cannot check ")


@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_directory_problem_takes_a_gone_directory_for_absent_not_a_problem(tmp_path):
    """#243 F17, round 10: absence at the ownership lookup is `GONE`, never a refusal."""
    assert state.directory_problem(tmp_path / "gone", True, platform="linux") is state.GONE


@pytest.mark.td("AS11")
def test_a_missing_file_or_directory_is_lost(sdir):
    missing_file = read(sdir)
    assert isinstance(missing_file, Lost) and missing_file.reason == "state file missing"
    missing_dir = read(sdir / "gone")
    assert isinstance(missing_dir, Lost) and missing_dir.reason == "state file missing"


# --- AS12: separate from the lock directory ----------------------------------------------


@pytest.mark.td("AS12")
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux's tmpfs lock directory")
def test_state_survives_an_emptied_lock_directory(tmp_path, sdir):
    s = load_settings({P + "ALLOW_UNAUTHENTICATED": "true"})
    assert s.state_dir != s.lock_dir
    assert not s.state_dir.is_relative_to(s.lock_dir)
    lock = tmp_path / "run"
    lock.mkdir()
    (lock / "node.lock").write_text("")
    assert isinstance(state.write_atomic(sdir, OFFLINE), Written)
    for name in os.listdir(lock):  # a reboot empties the tmpfs
        os.remove(lock / name)
    assert read(sdir) == OFFLINE


# --- AS13: init-state ----------------------------------------------------------------------


@pytest.mark.td("AS13")
@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="needs a non-root caller on POSIX")
@pytest.mark.parametrize("existing", [False, True])
def test_init_state_checks_the_parent_chain_before_it_creates_anything(
    tmp_path: Path, existing: bool
) -> None:
    """Production mode judges the parents first: pytest's temporary directories sit under
    the caller's own, which is not root's (#260 F12-B)."""
    d = tmp_path / "new"
    if existing:
        d.mkdir(mode=0o700)
    result = state.init_state(d, test_mode=False)
    assert result.outcome == "failed"
    assert "not root" in result.detail
    assert not (d / state.FILE_NAME).exists()
    assert d.exists() is existing


@pytest.mark.td("AS13")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_init_state_reports_a_parent_it_cannot_look_up_and_never_initialises(
    tmp_path: Path,
) -> None:
    class Recording(state.RealFs):
        def __init__(self) -> None:
            self.creations: list[Path] = []

        def mkdir(self, path: Path, mode: int) -> None:
            self.creations.append(path)
            super().mkdir(path, mode)

        def open_excl(self, path: Path, mode: int) -> int:
            self.creations.append(path)
            return super().open_excl(path, mode)

    fs = Recording()
    d = tmp_path / "gone" / "state"
    result = state.init_state(d, test_mode=False, fs=fs)
    assert result.outcome == "failed"
    gone = str(tmp_path / "gone")
    assert gone in result.detail
    assert os.strerror(errno.ENOENT) in result.detail
    # the lookup refusal stopped it before the write path: no mkdir or file was attempted
    assert fs.creations == []


@pytest.mark.td("AS13")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
@pytest.mark.parametrize("test_mode", [False, True])
def test_init_state_refuses_another_accounts_directory_before_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_mode: bool
) -> None:
    """The parent chain is made to pass (a runner's temporary directory is not root's), so
    the refusal is the directory's owner and nothing else."""
    d = tmp_path / "theirs"
    d.mkdir(mode=0o700)
    monkeypatch.setattr(state, "parents_problem", lambda *a, **kw: None)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(d).st_uid + 1)
    result = state.init_state(d, test_mode=test_mode)
    assert result.outcome == "failed"
    assert str(d) in result.detail
    assert str(os.stat(d).st_uid) in result.detail
    assert not (d / state.FILE_NAME).exists()
    assert list(d.iterdir()) == []


@pytest.mark.td("AS13")
def test_init_state_creates_an_online_state(tmp_path):
    d = tmp_path / "new"
    result = state.init_state(d, test_mode=True)
    assert result.outcome == "created"
    got = read(d)
    assert isinstance(got, AdminState)
    assert (got.offline, got.reason, got.since, got.changed_by, got.revision) == (
        False,
        None,
        None,
        None,
        0,
    )
    assert got.epoch != state.ZERO_EPOCH and len(got.epoch) == 32
    if POSIX:
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(d / state.FILE_NAME).st_mode) == 0o600
    other = state.init_state(tmp_path / "other", test_mode=True)
    assert read(tmp_path / "other").epoch != got.epoch  # type: ignore[union-attr]
    assert other.outcome == "created"


@pytest.mark.td("AS13")
def test_init_state_leaves_a_valid_file(sdir):
    assert isinstance(state.write_atomic(sdir, OFFLINE), Written)
    before = (sdir / state.FILE_NAME).read_bytes()
    assert state.init_state(sdir, test_mode=True).outcome == "already"
    assert (sdir / state.FILE_NAME).read_bytes() == before


@pytest.mark.td("AS13")
def test_init_state_never_overwrites_an_unreadable_file(sdir):
    (sdir / state.FILE_NAME).write_bytes(b"{broken")
    result = state.init_state(sdir, test_mode=True)
    assert result.outcome == "unreadable"
    assert (sdir / state.FILE_NAME).read_bytes() == b"{broken"


@pytest.mark.td("AS13")
def test_init_state_never_overwrites_a_too_deep_file(sdir):
    deep = UNREADABLE_CASES["too-deep"]
    (sdir / state.FILE_NAME).write_bytes(deep)
    result = state.init_state(sdir, test_mode=True)
    assert result.outcome == "unreadable"
    assert (sdir / state.FILE_NAME).read_bytes() == deep


@pytest.mark.skipif(not POSIX, reason="POSIX modes")
def test_init_state_tightens_an_existing_directory(tmp_path):
    d = tmp_path / "vol"
    d.mkdir()
    os.chmod(d, 0o755)  # nosec B103 # the loose mode a volume gets, which init-state must tighten
    assert state.init_state(d, test_mode=True).outcome == "created"
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    assert isinstance(read(d), AdminState)


@pytest.mark.skipif(not POSIX, reason="POSIX modes")
def test_init_state_leaves_a_symlink_or_file_untouched(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    os.chmod(target, 0o755)  # nosec B103 # a mode init-state must not change through a link
    link = tmp_path / "link"
    link.symlink_to(target)
    result = state.init_state(link, test_mode=True)
    assert result.outcome == "failed" and "not a directory" in result.detail
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o755
    assert list(target.iterdir()) == []

    plain = tmp_path / "plain"
    plain.write_bytes(b"content")
    os.chmod(plain, 0o644)
    result = state.init_state(plain, test_mode=True)
    assert result.outcome == "failed" and "not a directory" in result.detail
    assert stat.S_IMODE(os.stat(plain).st_mode) == 0o644
    assert plain.read_bytes() == b"content"


def test_init_state_reports_a_failed_write(tmp_path):
    result = state.init_state(tmp_path / "d", fs=FaultyFs("mkdir"), test_mode=True)
    assert result.outcome == "failed"
    assert "injected mkdir failure" in result.detail


def env_for(tmp_path: Path) -> dict[str, str]:
    return {P + "ALLOW_UNAUTHENTICATED": "true", P + "STATE_DIR": str(tmp_path / "st")}


@pytest.mark.td("AS13")
def test_the_init_state_command(tmp_path, monkeypatch, capsys):
    for k, v in env_for(tmp_path).items():
        monkeypatch.setenv(k, v)
    assert app.main(["init-state"]) == 0
    assert "created" in capsys.readouterr().out
    assert app.main(["init-state"]) == 0
    assert "already initialised" in capsys.readouterr().out
    (tmp_path / "st" / state.FILE_NAME).write_bytes(b"[]")
    assert app.main(["init-state"]) == 1
    assert "not overwritten" in capsys.readouterr().err
    assert (tmp_path / "st" / state.FILE_NAME).read_bytes() == b"[]"


def test_the_init_state_command_reports_config_and_write_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(P + "STATE_DIR", str(tmp_path / "st"))  # outside test mode
    assert app.main(["init-state"]) == 2
    assert "SERIATIM_NODE_STATE_DIR" in capsys.readouterr().err
    monkeypatch.setenv(P + "ALLOW_UNAUTHENTICATED", "true")
    monkeypatch.setenv(P + "STATE_DIR", str(tmp_path / "no" / "parent" / "st"))
    assert app.main(["init-state"]) == 1
    assert "failed" in capsys.readouterr().err


def test_init_state_takes_no_other_arguments(capsys):
    assert app.main(["init-state", "--force"]) == 2
    assert "init-state" in capsys.readouterr().err


# --- the missing directory (TD §2.1) -------------------------------------------------------


def test_a_missing_directory_is_not_recreated_by_default(tmp_path):
    d = tmp_path / "gone"
    result = state.write_atomic(d, OFFLINE)
    assert result == FailedBefore(state.NO_DIRECTORY)
    assert not d.exists()


def test_a_missing_directory_is_recreated_when_asked(tmp_path):
    d = tmp_path / "gone"
    assert isinstance(state.write_atomic(d, OFFLINE, create_dir=True), Written)
    assert read(d) == OFFLINE
    if POSIX:
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    failed = state.write_atomic(tmp_path / "x", OFFLINE, create_dir=True, fs=FaultyFs("mkdir"))
    assert isinstance(failed, FailedBefore) and "cannot create" in failed.error


# --- AS34, the state-directory part --------------------------------------------------------


@pytest.mark.td("AS34")
def test_state_dir_is_test_mode_only(tmp_path):
    with pytest.raises(ConfigError, match="SERIATIM_NODE_STATE_DIR: allowed only with"):
        load_settings({P + "STATE_DIR": str(tmp_path)})
    s = load_settings({P + "STATE_DIR": str(tmp_path), P + "ALLOW_UNAUTHENTICATED": "true"})
    assert s.state_dir == tmp_path
    assert load_settings({P + "ALLOW_UNAUTHENTICATED": "true"}).state_dir == (
        state.default_state_dir()
    )


class Stat:
    """An `lstat` over a table of (uid, mode) per path."""

    def __init__(self, table: dict[Path, tuple[int, int]]) -> None:
        self.table = table

    def __call__(self, path: Path) -> os.stat_result:
        uid, mode = self.table[path]
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))


D = stat.S_IFDIR
STATE = Path("/var/lib/seriatim")
GOOD = {
    STATE: (1000, D | 0o700),
    Path("/var/lib"): (0, D | 0o755),
    Path("/var"): (0, D | 0o755),
    Path("/"): (0, D | 0o755),
}


def own(
    table: dict[Path, tuple[int, int]],
    test_mode: bool = False,
    links: dict[str, str] | None = None,
) -> str | None:
    def realpath(p: str) -> str:
        return (links or {}).get(p, p)

    return state.check_ownership(STATE, test_mode, lstat=Stat(table), euid=1000, realpath=realpath)


def test_parents_are_judged_along_their_real_path():
    """A root-owned symlink parent (`/var/lib` -> `/data/lib`) is followed: its target's
    chain is checked, never the link's own mode (self-review finding 6)."""
    real = {
        STATE: (1000, D | 0o700),
        Path("/data/lib"): (0, D | 0o755),
        Path("/data"): (0, D | 0o755),
        Path("/"): (0, D | 0o755),
    }
    links = {str(STATE.parent): str(Path("/data/lib"))}
    assert own(real, links=links) is None
    loose = real | {Path("/data"): (0, D | 0o777)}
    assert f"{Path('/data')} is group or other writable" in (own(loose, links=links) or "")


def test_ownership_accepts_the_install_layout():
    assert own(GOOD) is None
    sticky = GOOD | {Path("/var/lib"): (0, D | 0o1777)}
    assert own(sticky) is None


@pytest.mark.td("AS34")
@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({Path("/var/lib"): (0, D | 0o775)}, f"{Path('/var/lib')} is group or other writable"),
        ({Path("/var"): (0, D | 0o757)}, f"{Path('/var')} is group or other writable"),
        (
            {Path("/var/lib"): (1000, D | 0o755)},
            f"{Path('/var/lib')} is owned by uid 1000, not root",
        ),
        ({STATE: (1000, D | 0o750)}, f"{STATE} has group or other permission bits"),
        ({STATE: (1000, D | 0o701)}, f"{STATE} has group or other permission bits"),
        ({STATE: (0, D | 0o700)}, f"{STATE} is owned by uid 0, not the sidecar's uid 1000"),
        ({STATE: (1000, stat.S_IFLNK | 0o777)}, f"{STATE} is not a directory"),
    ],
)
def test_ownership_refuses(change, needle):
    problem = own(GOOD | change)
    assert problem is not None and needle in problem  # each needle names its path


@pytest.mark.td("AS34")
def test_test_mode_checks_only_the_directory():
    loose_parents = GOOD | {Path("/var/lib"): (1000, D | 0o777)}
    assert own(loose_parents, test_mode=True) is None
    assert own(loose_parents | {STATE: (1000, D | 0o770)}, test_mode=True) is not None


@pytest.mark.td("AS34")
@pytest.mark.skipif(not POSIX, reason="POSIX ownership")
def test_a_refused_directory_is_unreadable_and_logged(sdir, caplog):
    assert isinstance(state.write_atomic(sdir, ONLINE), Written)
    os.chmod(sdir, 0o750)  # nosec B103 # a too-open directory, which read() must refuse
    with caplog.at_level("ERROR", logger="seriatim_node.state"):
        result = read(sdir)
    assert isinstance(result, Lost) and result.reason == "state file unreadable"
    assert any(str(sdir) in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)


def test_ownership_check_error_is_unreadable(sdir):
    def boom(path: Path) -> os.stat_result:
        raise PermissionError(13, "denied")

    result = state.load(sdir, test_mode=True, platform="linux", lstat=boom, euid=1000)
    assert isinstance(result, Lost) and result.reason == "state file unreadable"


def test_a_parent_gone_at_the_ownership_lookup_is_missing(sdir):
    """#243 F17, round 10 (self-review): in production the parents are looked up too, and
    one not found means the directory is gone at its path: `GONE`, so `MISSING`."""

    def parent_gone(path: Path) -> os.stat_result:
        if path == sdir:
            return os.stat_result((D | 0o700, 0, 0, 1, 1000, 0, 0, 0, 0, 0))
        raise FileNotFoundError(2, "No such file or directory")

    seams = {"platform": "linux", "lstat": parent_gone, "euid": 1000}
    assert state.directory_problem(sdir, False, **seams) is state.GONE
    result = state.load(sdir, test_mode=False, **seams)
    assert isinstance(result, Lost) and result.reason == state.MISSING


def test_init_state_fails_on_a_directory_the_sidecar_would_refuse(sdir, monkeypatch):
    """Self-review finding 5: never a false success for an install step."""
    if not POSIX:
        pytest.skip("POSIX ownership")
    monkeypatch.setattr(state, "check_ownership", lambda d, t: f"{d} is owned by uid 0")
    result = state.init_state(sdir, test_mode=True)
    assert result.outcome == "failed"
    assert "the sidecar would refuse it" in result.detail
    assert state.init_state(sdir, test_mode=True).outcome == "failed"  # the "already" path too
    monkeypatch.setattr(state, "check_ownership", lambda d, t: (_ for _ in ()).throw(OSError(1)))
    assert "cannot check" in state.init_state(sdir, test_mode=True).detail


def test_windows_skips_the_posix_ownership_check(sdir):
    assert isinstance(state.write_atomic(sdir, ONLINE), Written)

    def boom(path: Path) -> os.stat_result:
        raise AssertionError("not called on Windows")

    assert state.load(sdir, platform="win32", lstat=boom) == ONLINE


def test_frozen_state():
    with pytest.raises(AttributeError):
        ONLINE.offline = True  # type: ignore[misc]
    assert replace(ONLINE, revision=2).revision == 2
