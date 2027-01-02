#!/usr/bin/env python3
"""Run a service and write and rotate its log (TD-slice-6 §3).

    logpipe.py LOG COMMAND [ARGUMENT...]

The command is a child with its stdout and stderr on one pipe, and this process is the only
writer of LOG. Between two writes, once LOG has passed 10 MB, it is renamed and a new one
opened, so no record is lost. SIGTERM is forwarded to the child, and this exits with the
child's status (128 plus the signal's number if a signal ended it), so launchd's KeepAlive
behaves as without it. Standard library only.
"""

from __future__ import annotations

import os
import select
import signal
import stat
import subprocess
import sys
import time

MAX_BYTES = 10 * 1024 * 1024
KEEP = 5  # the log and the four before it: LOG.1 is the newest of those
MAX_LINE = 64 * 1024  # a longer line is written in parts
POLL = 0.2
DRAIN = 5.0  # what the child left behind may hold the pipe open: stop reading after this


class Log:
    """The log file. A failed write drops that data and never stops the service."""

    def __init__(self, path: str, max_bytes: int) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.fd: int | None = None
        self.size = 0
        self.line = 0  # the bytes written of a line that has not ended

    def _open(self) -> None:
        # Non-blocking, so that a pipe nobody reads fails rather than holds the service up.
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK
        fd = os.open(self.path, flags | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("the log is not a regular file")
            os.fchmod(fd, 0o644)  # all may read, whatever the umask
        except OSError:
            os.close(fd)
            raise
        self.fd = fd
        self.size = info.st_size

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _rotate(self) -> None:
        self.close()
        try:
            for number in range(KEEP - 1, 0, -1):
                source = self.path if number == 1 else f"{self.path}.{number - 1}"
                if os.path.exists(source):
                    os.replace(source, f"{self.path}.{number}")
        except OSError:
            pass  # keep appending to the same file rather than lose records
        self._open()

    def write(self, data: bytes) -> None:
        try:
            if self.fd is None:
                self._open()
            # Between two lines, so a record is in one file; a line that never ends does not
            # stop the rotation for ever.
            if self.size > self.max_bytes and (not self.line or self.line > 2 * self.max_bytes):
                self._rotate()
            view = memoryview(data)
            while view:
                written = os.write(self.fd, view)
                self.size += written
                view = view[written:]
            end = data.rfind(b"\n")
            self.line = self.line + len(data) if end < 0 else len(data) - end - 1
        except OSError:
            self.close()


def copy(child: subprocess.Popen, log: Log) -> None:
    """Write the child's output to the log, whole lines at a time, until it is all read."""
    pipe = child.stdout.fileno()
    pending = b""
    deadline = None
    while True:
        if deadline is None and child.poll() is not None:
            deadline = time.monotonic() + DRAIN
        if select.select([pipe], [], [], POLL)[0]:
            chunk = os.read(pipe, 65536)
            if not chunk:
                break
            pending += chunk
            cut = pending.rfind(b"\n") + 1
            if not cut and len(pending) >= MAX_LINE:
                cut = len(pending)
            if cut:
                log.write(pending[:cut])
                pending = pending[cut:]
        if deadline is not None and time.monotonic() > deadline:
            break
    if pending:
        log.write(pending)


def run(path: str, command: list[str], max_bytes: int = MAX_BYTES) -> int:
    log = Log(path, max_bytes)
    child = None
    stopped = []

    def forward(signum: int, _frame: object) -> None:
        stopped.append(signum)
        if child is not None:
            child.send_signal(signum)

    signal.signal(signal.SIGTERM, forward)
    try:
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as error:
        log.write(f"logpipe: the command can't be started: {error.strerror}\n".encode())
        log.close()
        return 127
    if stopped:  # it came while the child was starting
        child.send_signal(stopped[0])
    copy(child, log)
    status = child.wait()
    log.close()
    return status if status >= 0 else 128 - status


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: logpipe.py LOG COMMAND [ARGUMENT...]", file=sys.stderr)
        return 2
    return run(argv[0], argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
