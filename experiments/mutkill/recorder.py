"""The pytest plugin that reports one run of a generated test to the harness (#335; README.md,
"What counts as a result").

It writes one JSON object a line to the pipe whose descriptor ``MUTKILL_PIPE_FD`` holds, as each
thing happens: ``start``, ``collect_error``, ``collected``, one ``report`` per test phase, one
``subtest`` per subtest; then, at the end, one ``rebound`` per name ``bindings.py`` saw rebound,
``bindings`` (whether it watched to the end, and the module's import) and
``finish``.  ``seq`` counts them from 0.
``result.py`` reads them.  ``MUTKILL_MODULE`` holds the path of the module under test.

It runs in the test's own process, so nothing here is proof against the test (README.md, "Where a
generated test runs").
"""

from __future__ import annotations

import json
import os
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
        self.watcher = Watcher(os.environ[MODULE])
        self.session: pytest.Session | None = None

    def send(self, event: str, **fields: Any) -> None:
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

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        self.session = session

    def finish(self) -> None:
        """The last cleanup: after every session-finish hook, any of which may still run the
        module's code or change the exit status."""
        if self.session is None:
            return
        intact = self.watcher.close()
        for name in list(self.watcher.rebound):
            self.send("rebound", name=name)
        self.send("bindings", intact=intact, loaded=self.watcher.loaded)
        self.send("finish", exitstatus=int(self.session.exitstatus))


# Before any conftest, one of which may import the module under test.
@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config) -> None:
    recorder = Recorder(int(os.environ[PIPE_FD]))
    recorder.send("start")
    # Cleanups run last in, first out, so one added this early runs after the plugins' own.
    early_config.add_cleanup(recorder.finish)
    early_config.pluginmanager.register(recorder, "mutkill-recorder")
    recorder.watcher.start()
