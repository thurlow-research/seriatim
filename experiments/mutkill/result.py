"""What one run of a generated test counts as, and whether its runs make a kill (#335; README.md,
"What counts as a result").

The supervisor gives ``classify`` what it saw of the test's process (``Observed``) and the bytes
``recorder.py`` sent.  A run is one of, the first that applies:

* ``infra``, ``timeout``, ``crash``: what the supervisor saw, whatever was sent;
* ``unobserved``: messages missing, repeated, out of order or at odds with the exit status;
* ``test_error``, ``pytest_error``, ``no_tests``;
* ``failed``: a test fails in its call phase;
* ``passed``: every test passes;
* ``not_passed``: none fails, but not every test passes (skipped or xfailed).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

PHASES = ("setup", "call", "teardown")
OUTCOMES = ("passed", "failed", "skipped")
RUNS = 3


@dataclass(frozen=True)
class Observed:
    """What the supervisor itself saw.  ``exit_status`` is negative for a signal."""

    exit_status: int
    infra: bool = False
    timed_out: bool = False
    hit_limit: bool = False  # the memory or the process limit


@dataclass(frozen=True)
class Run:
    kind: str
    failed: frozenset[str] = frozenset()  # the tests that fail in their call phase
    passed: frozenset[str] = frozenset()  # the tests that pass in a run of kind "passed"


@dataclass
class _Report:
    collected: list[str]
    reports: dict[tuple[str, str], tuple[str, bool]]  # (test, phase): (outcome, xfail)
    collect_errors: int
    subtests: dict[str, set[str]]  # test: the outcomes of its subtests


def classify(seen: Observed, sent: bytes) -> Run:
    if seen.infra:
        return Run("infra")
    if seen.timed_out:
        return Run("timeout")
    if seen.hit_limit or not 0 <= seen.exit_status <= 5:
        return Run("crash")
    report = _read(sent, seen.exit_status)
    if report is None:
        return Run("unobserved")
    return _outcome(report, seen.exit_status)


def _read(sent: bytes, exit_status: int) -> _Report | None:
    """The run's report, or None if the messages are incomplete or inconsistent."""
    if not sent.endswith(b"\n"):
        return None
    try:
        messages = [json.loads(line) for line in sent.split(b"\n")[:-1]]
        return _report(messages, exit_status)
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def _report(messages: list[Any], exit_status: int) -> _Report | None:
    if [m["seq"] for m in messages] != list(range(len(messages))) or len(messages) < 2:
        return None
    first, *body, last = messages
    if first["event"] != "start" or last["event"] != "finish":
        return None
    if last["exitstatus"] != exit_status:
        return None
    collected: list[str] | None = None
    report = _Report([], {}, 0, {})
    for message in body:
        event = message["event"]
        if event == "collect_error" and collected is None:
            report.collect_errors += 1
        elif event == "collected" and collected is None:
            collected = list(message["nodeids"])
            if len(set(collected)) != len(collected):
                return None
        elif event == "subtest" and collected is not None:
            if not _add_subtest(report, message):
                return None
        elif event == "report" and collected is not None:
            if not _add(report, collected, message):
                return None
        else:
            return None
    # Only an interrupted or broken session may end before its collection does.
    if collected is None and exit_status not in (2, 3, 4):
        return None
    report.collected = collected or []
    return report if _agrees(report, exit_status) else None


def _add(report: _Report, collected: Sequence[str], message: Any) -> bool:
    """Add a test phase's report; False if it is repeated, out of order or unknown."""
    nodeid, when, outcome = message["nodeid"], message["when"], message["outcome"]
    if nodeid not in collected or when not in PHASES or outcome not in OUTCOMES:
        return False
    done = tuple(phase for test, phase in report.reports if test == nodeid)
    set_up = report.reports.get((nodeid, "setup"), ("", False))[0] == "passed"
    # A test whose setup did not pass has no call phase.
    following = {(): "setup", ("setup",): "call" if set_up else "teardown"}
    following[("setup", "call")] = "teardown"
    in_order = following.get(done) == when
    if when == "call":
        # Any failed or skipped subtest decides, whatever the test's own report says.
        inner = report.subtests.get(nodeid, set())
        outcome = next((o for o in ("failed", "skipped") if o in inner or o == outcome), outcome)
    report.reports[(nodeid, when)] = (outcome, bool(message["xfail"]))
    return in_order


def _add_subtest(report: _Report, message: Any) -> bool:
    """Add a subtest's report; False unless its test is between setup and its call report."""
    nodeid, outcome = message["nodeid"], message["outcome"]
    done = [phase for test, phase in report.reports if test == nodeid]
    if message["when"] != "call" or done != ["setup"] or outcome not in OUTCOMES:
        return False
    report.subtests.setdefault(nodeid, set()).add(outcome)
    return report.reports[(nodeid, "setup")][0] == "passed"


def _failed(report: _Report) -> bool:
    return any(outcome == "failed" for outcome, _ in report.reports.values())


def _agrees(report: _Report, exit_status: int) -> bool:
    """Whether the exit status fits the reports."""
    if exit_status in (0, 1):
        # Every collected test ran to its end, and only a failure gives exit 1.
        ran = all((test, "teardown") in report.reports for test in report.collected)
        failed = _failed(report) or bool(report.collect_errors)
        return ran and bool(report.collected) and failed == (exit_status == 1)
    if exit_status == 5:
        return not report.collected and not report.reports
    return True


def _outcome(report: _Report, exit_status: int) -> Run:
    reports = report.reports
    if report.collect_errors or any(
        outcome == "failed" and when != "call" for (_, when), (outcome, _) in reports.items()
    ):
        return Run("test_error")
    if exit_status in (2, 3, 4):
        return Run("pytest_error")
    if not any(when == "call" for _, when in reports):
        return Run("no_tests")
    if exit_status == 1:
        return Run(
            "failed", frozenset(test for (test, _), (o, _) in reports.items() if o == "failed")
        )
    every = all(outcome == "passed" and not xfail for outcome, xfail in reports.values())
    if not every:
        return Run("not_passed")
    return Run("passed", passed=frozenset(test for test, when in reports if when == "call"))


def is_kill(test_file: str, mutant: Sequence[Run], original: Sequence[Run]) -> bool:
    """One test of ``test_file`` fails in all 3 mutant runs and passes in all 3 original runs."""
    if len(mutant) != RUNS or len(original) != RUNS:
        return False
    if any(run.kind != "failed" for run in mutant) or any(run.kind != "passed" for run in original):
        return False
    every = mutant[0].failed.intersection(
        *(run.failed for run in mutant[1:]), *(run.passed for run in original)
    )
    return any(test.startswith(f"{test_file}::") for test in every)
