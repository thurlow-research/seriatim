"""A real `state.Fs` with an `OSError` injected at one step, shared by the state and admin
tests (TD-slice-4c AS7, AS8)."""

from __future__ import annotations

import os
from pathlib import Path

from seriatim_node.state import RealFs


class FaultyFs(RealFs):
    """The real calls, with an `OSError` injected at one named step."""

    def __init__(self, fail: str, winerror: int | None = None, times: int = 1_000) -> None:
        self.fail = fail
        self.winerror = winerror
        self.times = times
        self.calls: list[str] = []
        self.moved = False

    def _maybe(self, step: str) -> None:
        self.calls.append(step)
        if step == self.fail and self.times > 0:
            self.times -= 1
            e = OSError(5, f"injected {step} failure")
            if self.winerror is not None:
                e.winerror = self.winerror  # type: ignore[attr-defined]
            raise e

    def open_excl(self, path, mode):
        self._maybe("open")
        return super().open_excl(path, mode)

    def write(self, fd, data):
        self._maybe("write")
        super().write(fd, data)

    def fsync(self, fd):
        self._maybe("fsync")
        super().fsync(fd)

    def replace(self, src, dst):
        self._maybe("replace")
        super().replace(src, dst)

    def fsync_dir(self, path):
        self._maybe("fsync_dir")
        super().fsync_dir(path)

    def move_file_ex(self, src, dst):
        if self.fail == "move_after":  # the rename happened, then the call failed
            os.replace(src, dst)
            self._maybe("move_after")
            return  # the fault is used up: that rename was the move
        self._maybe("move")
        os.replace(src, dst)

    def mkdir(self, path, mode):
        self._maybe("mkdir")
        super().mkdir(path, mode)


class MovedAwayOnOpen(RealFs):
    """Moves the directory away just before the temporary file is opened, so the write
    itself fails on the missing directory (#243 F17, self-review). Shared by the switch's
    unit tests and its HTTP tests (#237 F12)."""

    def __init__(self, sdir: Path) -> None:
        self.sdir, self.armed = sdir, False

    def open_excl(self, path, mode):  # type: ignore[no-untyped-def]
        if self.armed:
            self.armed = False
            os.rename(self.sdir, self.sdir.with_name("moved"))
        return super().open_excl(path, mode)
