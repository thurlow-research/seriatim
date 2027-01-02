"""deploy/macos/logpipe.py (TD-slice-6 §3): it runs a service and writes and rotates its log."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="a macOS script: POSIX pipes")

SCRIPT = Path(__file__).resolve().parents[3] / "deploy" / "macos" / "logpipe.py"

# 10 MB is the script's limit, so 6 records of 1 MB and a bit pass it, and 66 pass it six times.
RECORDS = "import sys\nfor i in range(66):\n    print('%06d' % i + 'x' * 1048576, flush=True)\n"


def start(log: Path, code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-I", str(SCRIPT), str(log), sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def numbers(path: Path) -> list[int]:
    return [int(line[:6]) for line in path.read_bytes().splitlines()]


@pytest.mark.td("MG2")
def test_five_logs_are_kept_and_no_record_is_lost_at_a_rotation(tmp_path: Path) -> None:
    log = tmp_path / "node.log"
    assert start(log, RECORDS).wait(timeout=60) == 0

    kept = [log.with_name(f"node.log.{n}") for n in (4, 3, 2, 1)] + [log]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(p.name for p in kept)
    found = [n for path in kept for n in numbers(path)]
    # The newest records, in order and with none missing; only whole old files are gone.
    assert found == list(range(found[0], 66))
    assert found[0] > 0
    for path in kept[:-1]:
        assert 10 * 1024 * 1024 < path.stat().st_size < 12 * 1024 * 1024


@pytest.mark.td("MG2")
def test_both_streams_are_logged_and_the_child_status_is_returned(tmp_path: Path) -> None:
    log = tmp_path / "node.log"
    code = (
        "import sys\nprint('out', flush=True)\n"
        "print('err', file=sys.stderr, flush=True)\n"
        "sys.stdout.write('no newline')\nsys.exit(7)\n"
    )

    assert start(log, code).wait(timeout=30) == 7
    assert log.read_bytes().split(b"\n") == [b"out", b"err", b"no newline"]
    assert log.stat().st_mode & 0o777 == 0o644


@pytest.mark.td("MG2")
def test_sigterm_reaches_the_child_and_its_status_is_returned(tmp_path: Path) -> None:
    log = tmp_path / "node.log"
    code = (
        "import signal, sys, time\n"
        "def stop(*_):\n    print('stopping', flush=True)\n    sys.exit(3)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "print('ready', flush=True)\ntime.sleep(60)\n"
    )
    process = start(log, code)
    deadline = time.monotonic() + 30
    while not (log.exists() and log.read_bytes() == b"ready\n"):
        assert time.monotonic() < deadline
        time.sleep(0.05)

    process.send_signal(signal.SIGTERM)

    assert process.wait(timeout=30) == 3
    assert log.read_text() == "ready\nstopping\n"


@pytest.mark.td("MG2")
def test_a_child_ended_by_a_signal_gives_128_plus_its_number(tmp_path: Path) -> None:
    code = "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"

    assert start(tmp_path / "x.log", code).wait(timeout=30) == 128 + signal.SIGKILL


@pytest.mark.td("MG2")
def test_a_grandchild_holding_the_pipe_does_not_keep_it_running(tmp_path: Path) -> None:
    log = tmp_path / "ollama.log"
    code = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(p.pid, flush=True)\n"
    )
    process = start(log, code)
    try:
        assert process.wait(timeout=30) == 0
    finally:
        os.kill(int(log.read_text()), signal.SIGKILL)


@pytest.mark.td("MG2")
def test_a_long_record_after_other_output_stays_in_one_file(tmp_path: Path) -> None:
    log = tmp_path / "node.log"
    code = "for size in (9, 12):\n    print('%06d' % size + 'x' * (size * 1048576), flush=True)\n"

    assert start(log, code).wait(timeout=60) == 0

    kept = [path for path in (log.with_name("node.log.1"), log) if path.exists()]
    lines = [line for path in kept for line in path.read_bytes().splitlines()]
    assert sorted(len(line) for line in lines) == [6 + 9 * 1048576, 6 + 12 * 1048576]


@pytest.mark.td("MG2")
def test_what_a_grandchild_writes_after_the_child_has_gone_is_logged(tmp_path: Path) -> None:
    log = tmp_path / "node.log"
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c',\n"
        "    'import time; time.sleep(1); print(\"late\", flush=True)'])\n"
    )

    assert start(log, code).wait(timeout=30) == 0
    assert log.read_bytes() == b"late\n"


@pytest.mark.td("MG2")
@pytest.mark.parametrize("read", [False, True], ids=["unread", "read"])
def test_a_pipe_at_the_log_path_does_not_hold_the_service_up(tmp_path: Path, read: bool) -> None:
    log = tmp_path / "node.log"
    os.mkfifo(log)
    reader = os.open(log, os.O_RDONLY | os.O_NONBLOCK) if read else None
    try:
        process = start(log, "import sys\nprint('x' * 1048576)\nsys.exit(7)\n")
        try:
            assert process.wait(timeout=30) == 7
        finally:
            process.kill()
        if reader is not None:
            assert os.read(reader, 1) == b""  # nothing was written into it
    finally:
        if reader is not None:
            os.close(reader)


def test_a_command_that_cannot_start_is_logged_and_gives_127(tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    process = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(log), str(tmp_path / "missing")],
        capture_output=True,
        timeout=30,
    )

    assert process.returncode == 127
    assert log.read_text().startswith("logpipe: the command can't be started: ")


def test_without_a_command_it_says_how_to_run_it(tmp_path: Path) -> None:
    process = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(tmp_path / "x.log")],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert process.returncode == 2
    assert process.stderr.startswith("usage: logpipe.py LOG COMMAND")
    assert list(tmp_path.iterdir()) == []
