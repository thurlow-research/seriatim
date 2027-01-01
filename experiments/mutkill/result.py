"""What one run of a generated test counts as, and whether its runs make a kill (#335; README.md,
"What counts as a result").

The supervisor gives ``classify`` what it saw of the test's process (``Observed``) and the bytes
``recorder.py`` sent.  A run is one of, the first that applies:

* ``infra``, ``timeout``, ``crash``: what the supervisor saw, whatever was sent;
* ``unobserved``: messages dropped, missing, repeated, out of order or at odds with the exit status,
  or the module's bindings not watched to the end; or tests that ran to a result without the
  module's import having been watched;
* ``rebound``: something other than the module under test rebound one of its names;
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
    lost: bool = False  # some of what the run sent was dropped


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
    active: str | None = None  # the test whose teardown report is still to come
    runs_call: bool = False  # pytest's own report of its setup says "passed"
    subtests: frozenset[str] = frozenset()  # subtest outcomes waiting for their phase's report
    fixture_failed: bool = False  # a subtest failed in a fixture phase that never reported
    rebound: bool = False
    loaded: bool = False  # the module under test was imported, and watched


def classify(seen: Observed, sent: bytes) -> Run:
    if seen.infra:
        return Run("infra")
    if seen.timed_out:
        return Run("timeout")
    if seen.hit_limit or not 0 <= seen.exit_status <= 5:
        return Run("crash")
    report = None if seen.lost else _read(sent, seen.exit_status)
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


def _field(message: Any, name: str, kind: type) -> Any:
    """``message[name]``; TypeError unless it is exactly a ``kind``, so ``True`` is not 1."""
    value = message[name]
    if type(value) is not kind:
        raise TypeError(name)
    return value


def _report(messages: list[Any], exit_status: int) -> _Report | None:
    if [_field(m, "seq", int) for m in messages] != list(range(len(messages))):
        return None
    if len(messages) < 2:
        return None
    first, *body, last = messages
    if first["event"] != "start" or last["event"] != "finish":
        return None
    if _field(last, "exitstatus", int) != exit_status:
        return None
    # The last message before "finish" says whether the module's bindings were watched throughout.
    if not body or body[-1]["event"] != "bindings" or not _field(body[-1], "intact", bool):
        return None
    collected: list[str] | None = None
    report = _Report([], {}, 0, loaded=_field(body[-1], "loaded", bool))
    for message in body[:-1]:
        event = message["event"]
        if event == "rebound":
            _field(message, "name", str)
            report.rebound = True
        elif event == "collect_error" and collected is None:
            _field(message, "nodeid", str)
            report.collect_errors += 1
        elif event == "collected" and collected is None:
            collected = _field(message, "nodeids", list)
            if any(type(nodeid) is not str for nodeid in collected):
                return None
            if len(set(collected)) != len(collected):
                return None
        elif event == "subtest" and collected is not None:
            if not _add_subtest(report, collected, message):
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


def _next_phase(report: _Report, collected: Sequence[str], nodeid: str) -> str | None:
    """The phase ``nodeid`` is in, or None if pytest, which runs one test at a time, can't be."""
    if nodeid not in collected or report.active not in (None, nodeid):
        return None
    done = tuple(phase for test, phase in report.reports if test == nodeid)
    if report.active is None:
        if done:
            return None
        report.active = nodeid
    if not done:
        return "setup"
    # A test whose setup did not pass has no call phase.
    if done == ("setup",) and report.runs_call:
        return "call"
    return "teardown"


def _add(report: _Report, collected: Sequence[str], message: Any) -> bool:
    """Add a test phase's report; False if it is repeated, out of order or unknown."""
    nodeid, when = _field(message, "nodeid", str), _field(message, "when", str)
    outcome, xfail = _field(message, "outcome", str), _field(message, "xfail", bool)
    if outcome not in OUTCOMES or _next_phase(report, collected, nodeid) != when:
        return False
    if when == "setup":
        report.runs_call = outcome == "passed"
    elif when == "teardown":
        report.active = None
    report.reports[(nodeid, when)] = (_decided(report.subtests, outcome), xfail)
    report.subtests = frozenset()
    return True


def _decided(subtests: frozenset[str], outcome: str) -> str:
    """Any failed or skipped subtest decides its phase, whatever the phase's own report says."""
    return next((o for o in ("failed", "skipped") if o in subtests or o == outcome), outcome)


def _add_subtest(report: _Report, collected: Sequence[str], message: Any) -> bool:
    """Hold a subtest's outcome for the phase it ran in; False if it has no such phase.

    pytest says "call" for every subtest, one in a fixture's setup or teardown too, so its place
    among the reports gives its phase: it comes before that phase's own report.
    """
    nodeid, when = _field(message, "nodeid", str), _field(message, "when", str)
    outcome = _field(message, "outcome", str)
    _field(message, "xfail", bool)
    phase = _next_phase(report, collected, nodeid)
    if when != "call" or outcome not in OUTCOMES or phase is None:
        return False
    report.subtests |= {outcome}
    if outcome == "failed" and phase != "call":
        report.fixture_failed = True
    return True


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
    if report.rebound:
        return Run("rebound")
    reports = report.reports
    # ``fixture_failed`` also covers a run that stopped before the phase reported.
    if (
        report.collect_errors
        or report.fixture_failed
        or any(
            outcome == "failed" and when != "call" for (_, when), (outcome, _) in reports.items()
        )
    ):
        return Run("test_error")
    if exit_status in (2, 3, 4):
        return Run("pytest_error")
    if not any(when == "call" for _, when in reports):
        return Run("no_tests")
    # Only here, so that a run whose import failed still says how.
    if not report.loaded:
        return Run("unobserved")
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
