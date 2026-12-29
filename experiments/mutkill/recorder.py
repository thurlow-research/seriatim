"""The pytest plugin that reports one run of a generated test to the harness (#335; README.md,
"What counts as a result").

It writes one JSON object a line to the pipe whose descriptor ``MUTKILL_PIPE_FD`` holds, as each
thing happens: ``start``, ``collect_error``, ``collected``, one ``report`` per test phase, one
``subtest`` per subtest, one ``rebound`` per name ``bindings.py`` sees rebound, ``bindings``
(whether it watched to the end) and ``finish``.  ``seq`` counts them from 0.
``result.py`` reads them.  ``MUTKILL_MODULE`` holds the path of the module under test.

It runs in the test's own process, so nothing here is proof against the test (README.md, "Where a
generated test runs").
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Generator
from itertools import count
from typing import Any

import pytest
from bindings import Watcher

PIPE_FD = "MUTKILL_PIPE_FD"
MODULE = "MUTKILL_MODULE"


class Recorder:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.seq = count()
        self.lock = threading.RLock()  # any thread may report a rebinding
        self.watcher = Watcher(os.environ[MODULE], lambda name: self.send("rebound", name=name))

    def send(self, event: str, **fields: Any) -> None:
        with self.lock:
            line = json.dumps({"seq": next(self.seq), "event": event, **fields}) + "\n"
            data = memoryview(line.encode("utf-8"))
            while data:
                data = data[os.write(self.fd, data) :]

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.send("collect_error", nodeid=report.nodeid)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.send("collected", nodeids=[item.nodeid for item in session.items])

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        # A subtest has its test's nodeid and "call" phase, beside the test's own report.
        self.send(
            "subtest" if isinstance(report, pytest.SubtestReport) else "report",
            nodeid=report.nodeid,
            when=report.when,
            outcome=report.outcome,
            xfail=hasattr(report, "wasxfail"),
        )

    @pytest.hookimpl(wrapper=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> Generator[None]:
        # Sent after every other hook, any of which may still change the exit status.
        yield
        self.send("bindings", intact=self.watcher.close())
        self.send("finish", exitstatus=int(session.exitstatus))


# Before any conftest, one of which may import the module under test.
@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    recorder = Recorder(int(os.environ[PIPE_FD]))
    recorder.send("start")
    early_config.pluginmanager.register(recorder, "mutkill-recorder")
    recorder.watcher.start()
