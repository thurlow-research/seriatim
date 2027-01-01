"""The metrics file (SPEC REQ-67; TD-slice-4d §2.1, §2.2): the registry, the renderer and the
writer. The writer runs against a real directory under `tmp_path`."""

from __future__ import annotations

import ctypes
import errno
import json
import math
import os
import re
import stat
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from harness import key_tables

from seriatim_node import __version__, metrics
from seriatim_node.app import RequestLog, create_app
from seriatim_node.app import main as app_main
from seriatim_node.auth import new_key
from seriatim_node.config import ConfigError, Settings, load_settings
from seriatim_node.metrics import NAME, Gauge, Registry, Writer, liveness

POSIX = sys.platform != "win32"
VAR = "SERIATIM_NODE_METRICS_TEXTFILE_DIR"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def samples(path: Path) -> dict[str, str]:
    """Each series in the file and its value."""
    text = path.read_text()
    return dict(row.rsplit(" ", 1) for row in text.splitlines() if not row.startswith("#"))


def writer(
    directory: Path,
    snapshot: Callable[[bool], bytes] | None = None,
    clock: Clock | None = None,
    interval_s: float = 15,
) -> Writer:
    registry = Registry("1.2.3")

    def live(up: bool) -> bytes:
        return registry.render(liveness(up, 5.0))

    return Writer(
        directory,
        snapshot or live,
        clock or Clock(),
        anyio.sleep,
        interval_s,
        log=RequestLog("INFO", "n1"),
    )


def icacls(*args: str) -> str:
    return subprocess.run(["icacls", *args], check=True, capture_output=True, text=True).stdout


def access_entries(path: Path) -> list[str]:
    """Windows: the file's access entries as icacls prints them."""
    rows = icacls(str(path)).replace(str(path), "").splitlines()
    return sorted(row.strip() for row in rows if ":(" in row)


def saved_acl(path: Path) -> str:
    """Windows: the file's access list as SDDL."""
    saved = path.parent.parent / f"{path.parent.name}.acl"
    icacls(str(path), "/save", str(saved))
    # icacls writes UTF-16 little-endian, with no byte-order mark
    return saved.read_text(encoding="utf-16-le")


def join_writes() -> None:
    for thread in threading.enumerate():
        if thread.name == "seriatim-metrics":
            thread.join(5)
            assert not thread.is_alive()


def lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, str]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def settings_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    config = tmp_path / "node.toml"
    config.write_text(key_tables([("a", "admin", new_key())]))
    return {"SERIATIM_NODE_CONFIG": str(config), **extra}


@pytest.mark.td("MX2")
def test_the_text_format_has_help_and_type_and_no_timestamps() -> None:
    registry = Registry("1.2.3")
    registry.counter("admissions_total", "A.", ["result"], {"result": ["busy", "acquired"]})
    registry.counter("errors_total", "E.", ["error_code"])
    registry.counter("plain_total", "P.")
    registry.histogram("hold_seconds", "H.", [1, 5])
    registry.inc("admissions_total", result="busy")
    registry.inc("errors_total", 2, error_code="X")
    for value in (0.5, 1, 3, 100):
        registry.observe("hold_seconds", value)
    gauges = [Gauge("slots", "S.", [({"state": "held"}, 1), ({"state": "free"}, 0.5)])]
    gauges.append(Gauge("absent", "N.", [({}, None)]))
    out = registry.render(gauges).decode()
    assert out == "".join(
        line + "\n"
        for line in [
            "# HELP seriatim_node_absent N.",
            "# TYPE seriatim_node_absent gauge",
            "# HELP seriatim_node_admissions_total A.",
            "# TYPE seriatim_node_admissions_total counter",
            'seriatim_node_admissions_total{result="acquired"} 0',
            'seriatim_node_admissions_total{result="busy"} 1',
            "# HELP seriatim_node_build_info The sidecar's version.",
            "# TYPE seriatim_node_build_info gauge",
            'seriatim_node_build_info{version="1.2.3"} 1',
            "# HELP seriatim_node_errors_total E.",
            "# TYPE seriatim_node_errors_total counter",
            'seriatim_node_errors_total{error_code="X"} 2',
            "# HELP seriatim_node_hold_seconds H.",
            "# TYPE seriatim_node_hold_seconds histogram",
            'seriatim_node_hold_seconds_bucket{le="1"} 2',
            'seriatim_node_hold_seconds_bucket{le="5"} 3',
            'seriatim_node_hold_seconds_bucket{le="+Inf"} 4',
            "seriatim_node_hold_seconds_sum 104.5",
            "seriatim_node_hold_seconds_count 4",
            "# HELP seriatim_node_plain_total P.",
            "# TYPE seriatim_node_plain_total counter",
            "seriatim_node_plain_total 0",
            "# HELP seriatim_node_slots S.",
            "# TYPE seriatim_node_slots gauge",
            'seriatim_node_slots{state="free"} 0.5',
            'seriatim_node_slots{state="held"} 1',
        ]
    )


@pytest.mark.td("MX2")
def test_a_typo_in_an_update_raises() -> None:
    registry = Registry("1")
    registry.counter("c_total", "C.", ["k"], {"k": ["a"]})
    registry.histogram("h", "H.", [1])
    with pytest.raises(KeyError):
        registry.inc("d_total", k="a")
    with pytest.raises(ValueError):
        registry.inc("c_total", other="a")
    with pytest.raises(ValueError):
        registry.inc("c_total", k="b")
    with pytest.raises(ValueError):
        registry.inc("h")
    with pytest.raises(ValueError):
        registry.observe("c_total", 1, k="a")
    with pytest.raises(ValueError):
        registry.counter("c_total", "again")
    with pytest.raises(ValueError):
        registry.render([Gauge("c_total", "clash", [])])
    assert [metrics._number(v) for v in (math.inf, -math.inf, 2.0)] == ["+Inf", "-Inf", "2"]


@pytest.mark.td("MX2")
@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_a_nonfinite_update_is_dropped_and_the_file_still_renders(bad: float) -> None:
    registry = Registry("1")
    registry.counter("c_total", "C.")
    registry.histogram("h", "H.", [1])
    registry.inc("c_total", bad)
    registry.observe("h", bad)
    registry.observe("h", 0.5)
    out = registry.render([Gauge("g", "G.", [({}, math.nan)])]).decode().splitlines()
    for row in ("c_total 0", "h_sum 0.5", "h_count 1", "g NaN"):
        assert f"seriatim_node_{row}" in out


@pytest.mark.td("MN11")
def test_a_label_value_is_escaped() -> None:
    out = Registry('a\\b"c\nd').render([])
    assert b'{version="a\\\\b\\"c\\nd"} 1\n' in out


@pytest.mark.td("MX2")
def test_help_text_is_escaped() -> None:
    registry = Registry("1")
    registry.counter("c_total", "a\\b\nc")
    assert b"# HELP seriatim_node_c_total a\\\\b\\nc\n" in registry.render([])


@pytest.mark.td("MX2")
def test_a_counter_never_falls() -> None:
    registry = Registry("1")
    registry.counter("c_total", "C.")
    registry.inc("c_total", 3)
    registry.inc("c_total", -1)
    assert b"\nseriatim_node_c_total 3\n" in registry.render([])


@pytest.mark.td("MN12")
def test_a_write_that_makes_no_progress_fails_and_is_retried(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def stuck(fd: int, data: bytes) -> int:
        calls.append(fd)
        assert len(calls) == 1, "the same bytes were tried again"
        return 0

    async def main() -> None:
        w = writer(tmp_path)
        with monkeypatch.context() as patch:
            patch.setattr(os, "write", stuck)
            await w.write(up=True)
        assert [p.name for p in tmp_path.iterdir()] == [f".{NAME}.lock"]
        await w.write(up=True)
        await w.close(5)

    anyio.run(main)
    assert (tmp_path / NAME).exists()
    assert [line["error"].split(":")[0] for line in lines(capsys)] == ["OSError"]


@pytest.mark.td("MX2", "MX4")
def test_a_write_leaves_one_complete_readable_file(tmp_path: Path) -> None:
    (tmp_path / f".{NAME}.99999.tmp").write_bytes(b"left over")
    seen: list[str] = []
    present: list[bool] = []  # was the target still there when its replacement was ready?
    real = os.replace

    def spy(source: Path, target: Path) -> None:
        seen.append(source.name)
        present.append(target.exists())
        real(source, target)

    async def main(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(os, "replace", spy)
        w = writer(tmp_path)
        await w.write(up=True)
        for _ in range(20):
            before = (tmp_path / NAME).read_bytes()
            await w.write(up=True)
            assert (tmp_path / NAME).read_bytes() == before
        await w.close(5)

    if not POSIX:  # an entry only this directory has, for the file to inherit (BUILTIN\Guests)
        icacls(str(tmp_path), "/grant", "*S-1-5-32-546:(OI)(CI)R")
    old = os.umask(0o077)
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            anyio.run(main, monkeypatch)
    finally:
        os.umask(old)
    assert seen and not any(name.endswith(".prom") for name in seen)
    assert present == [False] + [True] * (len(seen) - 1)
    assert sorted(p.name for p in tmp_path.iterdir()) == [f".{NAME}.lock", NAME]
    if POSIX:
        assert stat.S_IMODE((tmp_path / NAME).stat().st_mode) == 0o644
    else:
        (tmp_path / "plain").write_bytes(b"created in the directory the ordinary way")
        entries = access_entries(tmp_path / NAME)
        assert entries == access_entries(tmp_path / "plain")
        assert all("(I)" in entry for entry in entries)
        # The saved ACL is SDDL, the same in every language: `ID` is inherited, `BG` Guests
        assert re.search(r"\(A;[A-Z]*ID[A-Z]*;[^)]*;;;BG\)", saved_acl(tmp_path / NAME))


def held_replace(
    failures: int,
) -> tuple[Callable[[Path, Path], None], list[int], list[float]]:
    calls: list[int] = []
    waits: list[float] = []

    def replace(source: Path, target: Path) -> None:
        calls.append(1)
        if len(calls) <= failures:
            raise PermissionError("held open")

    return replace, calls, waits


@pytest.mark.td("MX5")
@pytest.mark.parametrize(("failures", "calls_made", "waits_made"), [(0, 1, 0), (5, 6, 5)])
def test_windows_retries_a_held_replace(failures: int, calls_made: int, waits_made: int) -> None:
    replace, calls, waits = held_replace(failures)
    metrics._replace(Path("a"), Path("b"), windows=True, replace=replace, sleep=waits.append)
    assert (len(calls), waits) == (calls_made, [0.1] * waits_made)


@pytest.mark.td("MX5")
@pytest.mark.parametrize(("windows", "calls_made"), [(True, 6), (False, 1)])
def test_a_replace_that_stays_refused_raises(windows: bool, calls_made: int) -> None:
    replace, calls, waits = held_replace(100)
    with pytest.raises(PermissionError):
        metrics._replace(Path("a"), Path("b"), windows=windows, replace=replace, sleep=waits.append)
    assert len(calls) == calls_made


@pytest.mark.td("MX5")
def test_a_file_held_open_keeps_the_old_complete_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(source: Path, target: Path) -> None:
        raise PermissionError("held open")

    async def main() -> None:
        w = writer(tmp_path)
        await w.write(up=True)
        if POSIX:  # only Windows refuses, by itself, to replace an open file
            monkeypatch.setattr(os, "replace", refuse)
        with open(tmp_path / NAME, "rb") as held:
            old = held.read()
            await w.write(up=False)
            assert (tmp_path / NAME).read_bytes() == old
        await w.close(5)

    anyio.run(main)
    assert [line["level"] for line in lines(capsys)] == ["WARNING"]


@pytest.mark.td("MX6", "MN12")
def test_a_missing_directory_warns_once_a_minute_and_then_recovers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "later"
    clock = Clock()

    async def main() -> None:
        w = writer(directory, clock=clock)
        for step in (0, 15, 44, 1):
            clock.now += step
            await w.write(up=True)
        directory.mkdir()
        await w.write(up=True)
        await w.close(5)

    anyio.run(main)
    logged = lines(capsys)
    assert [(line["event"], line["level"]) for line in logged] == [("metrics", "WARNING")] * 2
    assert logged[0]["file"] == str(directory / NAME)
    assert b"seriatim_node_up 0\n" in (directory / NAME).read_bytes()


@pytest.mark.td("MX6", "MN12")
def test_a_failed_replace_removes_the_temporary_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.replace
    failing = [True]

    def replace(source: Path, target: Path) -> None:
        if failing[0]:
            raise OSError("disk full")
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)

    async def main() -> None:
        w = writer(tmp_path)
        await w.write(up=True)
        assert sorted(p.name for p in tmp_path.iterdir()) == [f".{NAME}.lock"]
        failing[0] = False
        await w.write(up=True)
        await w.close(5)

    anyio.run(main)
    assert (tmp_path / NAME).exists()
    assert [line["error"].split(":")[0] for line in lines(capsys)] == ["OSError"]


@pytest.mark.td("MX9")
def test_a_second_writer_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def main() -> None:
        first = writer(tmp_path)
        await first.write(up=True)
        second = writer(tmp_path)
        with anyio.fail_after(5):
            await second.run()  # returns: nothing to do until a restart
        await second.write(up=False)
        await second.close(5)
        assert b"seriatim_node_up 1\n" in (tmp_path / NAME).read_bytes()
        await first.close(5)
        third = writer(tmp_path)  # the closed writer released the lock
        await third.write(up=True)
        await third.close(5)

    anyio.run(main)
    assert [(line["level"], line["file"]) for line in lines(capsys)] == [
        ("ERROR", str(tmp_path / NAME))
    ]


@pytest.mark.td("MN12")
def test_a_snapshot_that_raises_leaves_the_loop_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[bool] = []

    def snapshot(up: bool) -> bytes:
        calls.append(up)
        if len(calls) == 1:
            raise RuntimeError("no state")
        return b"ok\n"

    async def main() -> None:
        w = writer(tmp_path, snapshot, interval_s=0)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(w.run)
            with anyio.fail_after(5):
                while not (tmp_path / NAME).exists():
                    await anyio.sleep(0.01)
            tasks.cancel_scope.cancel()
        await w.close(5)
        join_writes()  # a write cancelled midway keeps the lock until it ends

    anyio.run(main)
    assert [line["error"].split(":")[0] for line in lines(capsys)] == ["RuntimeError"]


@pytest.mark.td("MN12")
def test_a_hung_write_holds_up_neither_shutdown_nor_a_second_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    started: list[int] = []
    real = os.replace

    def replace(source: Path, target: Path) -> None:
        started.append(1)
        release.wait(10)
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)

    async def main() -> None:
        w = writer(tmp_path)
        with anyio.move_on_after(0.2):
            await w.write(up=True)
        with anyio.fail_after(5):
            await w.write(up=True)  # one is running: nothing starts
            await w.close(5)  # and no `up 0` is written beside it
        assert started == [1]

    try:
        anyio.run(main)
    finally:
        release.set()
        join_writes()  # the write ends before the patches are undone


@pytest.mark.td("MN12")
def test_a_last_write_that_hangs_is_waited_for_only_so_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    monkeypatch.setattr(os, "replace", lambda source, target: release.wait(10))

    async def main() -> None:
        with anyio.fail_after(5):
            await writer(tmp_path).close(0.2)

    try:
        anyio.run(main)
    finally:
        release.set()
        join_writes()


@pytest.mark.td("MN12")
@pytest.mark.parametrize("during_shutdown", [False, True])
def test_a_write_that_outlives_shutdown_releases_the_lock_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_shutdown: bool
) -> None:
    release = threading.Event()
    real = os.replace

    def replace(source: Path, target: Path) -> None:
        release.wait(10)
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)

    async def main() -> None:
        first = writer(tmp_path)
        with anyio.fail_after(5):
            if not during_shutdown:  # a write in flight when shutdown begins
                with anyio.move_on_after(0.2):
                    await first.write(up=True)
            await first.close(0.2)
        second = writer(tmp_path)
        await second.write(up=True)  # refused: the first one's write still runs
        assert not (tmp_path / NAME).exists()
        release.set()
        join_writes()
        third = writer(tmp_path, lambda up: b"third\n")  # what neither other writer writes
        await third.write(up=True)
        assert (tmp_path / NAME).read_bytes() == b"third\n"
        await third.close(5)

    anyio.run(main)


@pytest.mark.td("MX6")
@pytest.mark.parametrize("target_exists", [True, False])
def test_a_linked_lock_file_is_not_followed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target_exists: bool
) -> None:
    directory = tmp_path / "collector"
    directory.mkdir()
    target = tmp_path / "elsewhere"
    if target_exists:
        target.write_bytes(b"untouched")
    try:
        (directory / f".{NAME}.lock").symlink_to(target)
    except OSError as e:  # Windows: only an elevated account or developer mode makes links
        if getattr(e, "winerror", None) != 1314:  # ERROR_PRIVILEGE_NOT_HELD
            raise
        pytest.skip("this account cannot create symbolic links")

    async def main() -> None:
        w = writer(directory)
        await w.write(up=True)
        await w.close(5)

    anyio.run(main)
    assert not (directory / NAME).exists()
    assert target.exists() == target_exists
    assert not target_exists or target.read_bytes() == b"untouched"
    assert [line["level"] for line in lines(capsys)] == ["WARNING"]


@pytest.mark.td("MX6")
def test_the_lock_handle_is_closed_when_it_gets_no_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Windows branch against stand-ins for `kernel32` and `msvcrt`, so it runs anywhere."""
    handle, closed = 42, []

    def create_file(*args: object) -> int:
        return handle

    def close_handle(h: int) -> None:
        closed.append(h)

    def refuse(h: int, flags: int) -> int:
        raise OSError(errno.EMFILE, "too many open files")

    kernel32 = SimpleNamespace(CreateFileW=create_file, CloseHandle=close_handle)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: kernel32, raising=False)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=refuse))
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(OSError) as caught:
        metrics._open_lock(tmp_path / f".{NAME}.lock")
    assert caught.value.errno == errno.EMFILE
    assert closed == [handle]


@pytest.mark.td("MN12")
def test_a_lock_that_is_slow_to_close_does_not_hold_up_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, entered = threading.Event(), threading.Event()
    real = os.close
    closers: list[int] = []

    async def main() -> None:
        w = writer(tmp_path)
        await w.write(up=True)
        lock_fd = w._lock_fd

        def close(fd: int) -> None:
            if fd == lock_fd:
                closers.append(threading.get_ident())
                entered.set()
                release.wait(10)
            real(fd)

        monkeypatch.setattr(os, "close", close)
        with anyio.fail_after(5):
            await w.close(0.2)
        assert entered.wait(5)  # the last write may have used up the 0.2 s
        assert len(closers) == 1 and closers[0] != threading.get_ident()
        release.set()
        join_writes()

    anyio.run(main)


@pytest.mark.td("MN12")
def test_shutdown_survives_having_no_thread_to_release_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    async def main() -> None:
        w = writer(tmp_path)
        await w.write(up=True)
        lock_fd = w._lock_fd
        assert lock_fd is not None
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", refuse)
            await w.close(5)
        os.close(lock_fd)  # left open for the process's exit

    anyio.run(main)


@pytest.mark.td("MX2")
def test_the_next_write_is_timed_from_the_last_ones_start(tmp_path: Path) -> None:
    clock = Clock()
    takes = [10.0, 10.0, 20.0, 1.0]
    started: list[float] = []

    def snapshot(up: bool) -> bytes:
        started.append(clock.now - 1000.0)
        clock.now += takes[len(started) - 1]  # the write's own time
        return b"ok\n"

    async def sleep(seconds: float) -> None:
        if len(started) == len(takes):
            await anyio.sleep_forever()
        clock.now += seconds

    async def main() -> None:
        w = Writer(tmp_path, snapshot, clock, sleep, log=RequestLog("INFO", "n1"))
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(w.run)
            with anyio.fail_after(5):
                while len(started) < len(takes):
                    await anyio.sleep(0.01)
            tasks.cancel_scope.cancel()
        assert started == [0, 15, 30, 50]  # before the last write, which close() adds
        takes.append(0.0)
        await w.close(5)
        join_writes()

    anyio.run(main)


@pytest.mark.td("MN1")
def test_the_setting_is_unset_by_default_and_must_be_absolute(tmp_path: Path) -> None:
    assert load_settings(settings_env(tmp_path)).metrics_textfile_dir is None
    directory = str(tmp_path)
    assert (
        load_settings(settings_env(tmp_path, **{VAR: directory})).metrics_textfile_dir == tmp_path
    )
    for relative in ("collector", ""):
        with pytest.raises(ConfigError) as refused:
            load_settings(settings_env(tmp_path, **{VAR: relative}))
        assert str(refused.value).startswith(f"{VAR}:")
        with pytest.raises(ValueError, match="not an absolute path"):  # built directly
            Settings.model_validate({"metrics_textfile_dir": relative})


@pytest.mark.td("MN1")
def test_unset_there_is_no_writer(tmp_path: Path) -> None:
    app: Any = create_app(load_settings(settings_env(tmp_path)))
    assert app._new_writer() is None


@pytest.mark.td("MN12")
def test_a_temporary_file_that_could_not_be_removed_does_not_block_later_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def main() -> None:
        w = writer(tmp_path)
        temporary = w._temporary
        await w.write(up=True)
        temporary.write_bytes(b"left by a write whose cleanup was refused")
        await w.write(up=False)
        await w.close(5)
        assert not temporary.exists()

    anyio.run(main)
    assert b"seriatim_node_up 0\n" in (tmp_path / NAME).read_bytes()


@pytest.mark.td("MX4")
def test_reads_during_repeated_writes_see_a_complete_file(tmp_path: Path) -> None:
    payloads = [bytes([letter]) * 200_000 for letter in b"ab"]
    turn = [0]

    def snapshot(up: bool) -> bytes:
        turn[0] += 1
        return payloads[turn[0] % 2]

    stop = threading.Event()
    seen: set[bytes] = set()  # distinct contents only: a list of every read can fill memory
    changes = [0]  # how often the reader saw one complete file give way to another

    def read() -> None:
        last = b""
        while not stop.wait(0.001):  # a gap in which Windows lets the file be replaced
            try:
                content = (tmp_path / NAME).read_bytes()
            except PermissionError:  # Windows can refuse a read that meets the replace
                continue
            except FileNotFoundError:
                if not POSIX:
                    continue
                content = b""  # the file was seeded, so a gap in publication is a failure
            seen.add(content)
            changes[0] += content != last
            last = content

    async def main() -> None:
        w = writer(tmp_path, snapshot)
        await w.write(up=True)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            with anyio.fail_after(30):  # until the reader has watched many replacements
                while changes[0] < 20:
                    await w.write(up=True)
                    await anyio.sleep(0.002)
        finally:
            stop.set()
            reader.join(5)
            await w.close(5)

    anyio.run(main)
    assert seen == set(payloads)


@pytest.mark.td("MX9")
@pytest.mark.skipif(not POSIX, reason="Windows refuses to rename a directory with an open file")
@pytest.mark.parametrize("taken", [True, False])
def test_a_replaced_directory_is_written_only_under_its_own_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], taken: bool
) -> None:
    directory = tmp_path / "collector"
    directory.mkdir()

    async def main() -> None:
        first = writer(directory, lambda up: b"first\n")
        await first.write(up=True)
        directory.rename(tmp_path / "old")
        directory.mkdir()
        second = writer(directory, lambda up: b"second\n")
        if taken:
            await second.write(up=True)
        await first.write(up=True)
        assert (directory / NAME).read_bytes() == (b"second\n" if taken else b"first\n")
        if not taken:  # the first writer now holds the new directory's lock
            await second.write(up=True)
            assert (directory / NAME).read_bytes() == b"first\n"
        await first.close(5)
        await second.close(5)

    anyio.run(main)
    assert [line["level"] for line in lines(capsys)] == ["ERROR"]


@pytest.mark.td("MX9")
@pytest.mark.skipif(not POSIX, reason="Windows refuses to rename a directory with an open file")
def test_a_directory_replaced_during_a_write_gets_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "collector"
    directory.mkdir()
    real = os.replace

    def swap(source: Path, target: Path) -> None:
        directory.rename(tmp_path / "old")  # after the last check, before the replace
        directory.mkdir()
        real(source, target)

    async def main() -> None:
        w = writer(directory)
        monkeypatch.setattr(os, "replace", swap)
        await w.write(up=True)
        await w.close(0)
        join_writes()

    anyio.run(main)
    assert not (directory / NAME).exists()
    assert lines(capsys)[0]["error"].startswith("FileNotFoundError")
    # TD-slice-4d §2.2: the temporary file stays with the renamed directory, never a `.prom`.
    left = [p.name for p in (tmp_path / "old").glob("*.tmp")]
    assert len(left) == 1 and not (tmp_path / "old" / NAME).exists()


@pytest.mark.td("MX9")
@pytest.mark.skipif(not POSIX, reason="Windows refuses to rename a directory with an open file")
def test_a_directory_replaced_before_the_temporary_file_is_created_gets_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "collector"
    directory.mkdir()

    async def main() -> None:
        w = writer(directory, lambda up: b"mine\n")
        await w.write(up=True)
        (directory / NAME).unlink()
        real = os.open
        swaps = [True]

        def swap_then_open(path: Path, flags: int, mode: int = 0o777) -> int:
            if swaps and str(path).endswith(".tmp"):  # after the first check
                swaps.pop()
                directory.rename(tmp_path / "old")
                directory.mkdir()
            return real(path, flags, mode)

        monkeypatch.setattr(os, "open", swap_then_open)
        await w.write(up=True)
        assert [p.name for p in directory.iterdir()] == [f".{NAME}.lock"]
        await w.write(up=True)  # under the new directory's lock
        assert (directory / NAME).read_bytes() == b"mine\n"
        await w.close(5)

    anyio.run(main)
    assert [line["level"] for line in lines(capsys)] == ["WARNING"]


@pytest.mark.td("MN12")
def test_a_late_release_that_fails_to_close_is_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    real_replace, real_close = os.replace, os.close
    uncaught: list[object] = []
    failed: list[int] = []
    entered = threading.Event()

    def replace(source: Path, target: Path) -> None:
        entered.set()
        release.wait(10)
        real_replace(source, target)

    async def main() -> None:
        w = writer(tmp_path)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(lambda: w.write(up=True))
            with anyio.fail_after(5):
                while not entered.is_set():  # the write holds the lock by now
                    await anyio.sleep(0.01)
            tasks.cancel_scope.cancel()
        await w.close(0.2)
        lock_fd = w._lock_fd

        def close(fd: int) -> None:
            real_close(fd)
            if fd == lock_fd:
                failed.append(fd)
                raise OSError(errno.EIO, "close failed")

        monkeypatch.setattr(os, "close", close)
        release.set()
        join_writes()
        assert failed == [lock_fd]

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(threading, "excepthook", uncaught.append)
    anyio.run(main)
    assert not uncaught


class Exposure:
    def current(self) -> str:
        return "unverified"

    async def first_check(self) -> None:
        return None

    async def run(self) -> None:
        await anyio.sleep_forever()


@pytest.mark.td("MX6", "MN11")
@pytest.mark.parametrize("present", [True, False])
def test_the_lifespan_writes_up_1_and_at_shutdown_up_0(tmp_path: Path, present: bool) -> None:
    out = tmp_path / "collector"
    if present:
        out.mkdir()
    environ = settings_env(tmp_path, **{VAR: str(out)})
    environ["SERIATIM_NODE_ALLOW_UNAUTHENTICATED"] = "true"
    environ["SERIATIM_NODE_STATE_DIR"] = str(tmp_path / "state")
    exposure: Any = Exposure()
    app: Any = create_app(load_settings(environ), exposure=exposure)

    async def main() -> None:
        with anyio.fail_after(5):
            async with app._lifespan(None):
                if present:
                    while not (out / NAME).exists():
                        await anyio.sleep(0.01)
                    written = samples(out / NAME)
                    assert written["seriatim_node_up"] == "1"
                    build = f'seriatim_node_build_info{{version="{__version__}"}}'
                    assert written[build] == "1"
                    # The file appears before the write is marked finished, and `close()`
                    # skips the last write while one is still running (TD-slice-4d §2.2).
                    await anyio.to_thread.run_sync(join_writes)
                else:
                    await anyio.sleep(0.05)  # a missing directory stops nothing
        if present:
            assert samples(out / NAME)["seriatim_node_up"] == "0"

    anyio.run(main)


@pytest.mark.td("MN1")
def test_a_relative_directory_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in settings_env(tmp_path, **{VAR: "collector"}).items():
        monkeypatch.setenv(name, value)
    assert app_main([]) == 2
    assert VAR in capsys.readouterr().err
