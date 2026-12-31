"""Tests for how the mutkill experiment reads a run (#335; experiments/mutkill)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "experiments" / "mutkill"
FILE = "test_new.py"


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


result = load("mutkill_result", HERE / "result.py")


def pytest_run(tmp_path: Path, source: str) -> tuple[int, bytes]:
    """Run ``source`` as the one test file under the recorder: exit status and messages."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / FILE).write_text(source, encoding="utf-8")
    (tmp_path / "under_test.py").write_text("UNDER_TEST = 1\n", encoding="utf-8")
    # A run counts only if the module under test was imported while watched.
    (tmp_path / "conftest.py").write_text("import under_test\n", encoding="utf-8")
    pipe = tmp_path / "pipe"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST", "COV_"))}
    env["PYTHONPATH"] = str(HERE)
    # The installed plugins are not what is tested, and loading them under the watcher, which
    # runs at every instruction, took most of each run (#740).
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    with pipe.open("wb") as sink:
        env["MUTKILL_PIPE_FD"] = str(sink.fileno())
        env["MUTKILL_MODULE"] = str(tmp_path / "under_test.py")
        command = [sys.executable, "-m", "pytest", "-p", "recorder", "-p", "no:cacheprovider", FILE]
        done = subprocess.run(
            command, cwd=tmp_path, env=env, pass_fds=(sink.fileno(),), capture_output=True
        )
    return done.returncode, pipe.read_bytes()


def fixture_subtest(setup: str = "pass", teardown: str = "pass") -> str:
    """One test behind a fixture that runs a subtest in its setup and another in its teardown."""
    return (
        "import pytest\n\n@pytest.fixture\ndef part(subtests):\n"
        f"    with subtests.test():\n        {setup}\n    yield\n"
        f"    with subtests.test():\n        {teardown}\n\ndef test_a(part):\n    pass\n"
    )


FIXTURE = "import pytest\n\n@pytest.fixture\ndef broken():\n    "

SUBTESTS = "import pytest\n\ndef test_a(subtests):\n    with subtests.test():\n        {}\n"
UNITTEST = (
    "import unittest\n\nclass TestA(unittest.TestCase):\n    def setUp(self):\n        {}\n\n"
    "    def test_a(self):\n        with self.subTest():\n            {}\n"
)


@pytest.mark.skipif(sys.platform == "win32", reason="the harness passes the pipe by descriptor")
@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("def test_a():\n    pass\n", "passed"),
        ("def test_a():\n    assert False\n", "failed"),
        ("import absent_module\n", "test_error"),
        (FIXTURE + "raise OSError\n\ndef test_a(broken):\n    pass\n", "test_error"),
        (FIXTURE + "yield\n    raise OSError\n\ndef test_a(broken):\n    pass\n", "test_error"),
        (
            FIXTURE + "raise OSError\n\ndef test_a(broken):\n    pass\n"
            "\ndef test_b():\n    assert False\n",
            "test_error",
        ),
        ("", "no_tests"),
        ("import pytest\n\n@pytest.mark.skip\ndef test_a():\n    pass\n", "no_tests"),
        ("import pytest\n\ndef test_a():\n    pytest.skip()\n", "not_passed"),
        ("import pytest\n\n@pytest.mark.xfail\ndef test_a():\n    pass\n", "not_passed"),
        ("import pytest\n\ndef test_a():\n    pytest.exit('stop', returncode=2)\n", "pytest_error"),
        ("import pytest\n\ndef test_a():\n    pytest.exit('stop', returncode=0)\n", "unobserved"),
        ("import os\n\ndef test_a():\n    os._exit(0)\n", "unobserved"),
        ("import os\n\ndef test_a():\n    os._exit(7)\n", "crash"),
        (SUBTESTS.format("pass"), "passed"),
        (SUBTESTS.format("assert False"), "failed"),
        (SUBTESTS.format("pytest.skip()"), "not_passed"),
        (UNITTEST.format("pass", "self.assertTrue(True)"), "passed"),
        (UNITTEST.format("pass", "self.assertTrue(False)"), "failed"),
        # pytest reports TestCase.setUp in the call phase, so it is a failure, not an error.
        (UNITTEST.format("raise OSError", "pass"), "failed"),
        (fixture_subtest(), "passed"),
        (fixture_subtest(setup="assert False"), "test_error"),
        (fixture_subtest(teardown="assert False"), "test_error"),
        (fixture_subtest(setup="pytest.skip()"), "not_passed"),
        (fixture_subtest(teardown="pytest.skip()"), "not_passed"),
        (fixture_subtest() + "\ndef test_b(part):\n    assert False\n", "failed"),
    ],
)
def test_real_runs(tmp_path: Path, source: str, kind: str) -> None:
    status, sent = pytest_run(tmp_path, source)
    assert result.classify(result.Observed(status), sent).kind == kind


@pytest.mark.skipif(sys.platform == "win32", reason="the harness passes the pipe by descriptor")
def test_failed_run_names_the_failing_tests(tmp_path: Path) -> None:
    source = "def test_a():\n    assert False\n\ndef test_b():\n    pass\n"
    status, sent = pytest_run(tmp_path, source)
    run = result.classify(result.Observed(status), sent)
    assert run.failed == {f"{FILE}::test_a"}


def messages(*body: dict[str, Any], status: int = 0) -> bytes:
    watched = {"event": "bindings", "intact": True, "loaded": True}
    whole = [{"event": "start"}, *body, watched, {"event": "finish", "exitstatus": status}]
    return b"".join(json.dumps({"seq": n, **m}).encode() + b"\n" for n, m in enumerate(whole))


def phase(when: str, outcome: str = "passed", nodeid: str = "t::a") -> dict[str, Any]:
    return {"event": "report", "nodeid": nodeid, "when": when, "outcome": outcome, "xfail": False}


COLLECTED = {"event": "collected", "nodeids": ["t::a"]}
PASSING = (COLLECTED, phase("setup"), phase("call"), phase("teardown"))
CUT = messages(*PASSING)[:-10]


@pytest.mark.parametrize(
    ("seen", "kind"),
    [
        ({"exit_status": 0, "infra": True, "timed_out": True, "hit_limit": True}, "infra"),
        ({"exit_status": -9, "timed_out": True, "hit_limit": True}, "timeout"),
        ({"exit_status": -9}, "crash"),
        ({"exit_status": 6}, "crash"),
        ({"exit_status": 1, "hit_limit": True}, "crash"),
        ({"exit_status": 0}, "unobserved"),
    ],
)
def test_the_order_of_causes_with_messages_missing(seen: dict[str, Any], kind: str) -> None:
    assert result.classify(result.Observed(**seen), CUT).kind == kind


def subtest(outcome: str = "passed", nodeid: str = "t::a") -> dict[str, Any]:
    return {**phase("call", outcome, nodeid), "event": "subtest"}


@pytest.mark.parametrize("before", ["setup", "teardown"])
def test_a_failed_fixture_subtest_outlasts_an_interrupted_run(before: str) -> None:
    body = [COLLECTED, subtest("failed")]
    if before == "teardown":
        body = [COLLECTED, phase("setup"), phase("call"), subtest("failed")]
    sent = messages(*body, status=2)
    assert result.classify(result.Observed(2), sent).kind == "test_error"


def test_a_run_stopped_in_the_middle_of_a_test_is_a_pytest_error() -> None:
    sent = messages(COLLECTED, phase("setup"), subtest(), status=2)
    assert result.classify(result.Observed(2), sent).kind == "pytest_error"


TWO = {"event": "collected", "nodeids": ["t::a", "t::b"]}
B = tuple(phase(when, nodeid="t::b") for when in ("setup", "call", "teardown"))


def test_two_tests_in_turn_pass() -> None:
    sent = messages(TWO, *PASSING[1:], *B)
    assert result.classify(result.Observed(0), sent).kind == "passed"


@pytest.mark.parametrize(
    "body",
    [
        # A second test while the first is still running.
        (TWO, PASSING[1], B[0], PASSING[2], PASSING[3], B[1], B[2]),
        (TWO, PASSING[1], subtest(nodeid="t::b"), *PASSING[2:], *B),
        (TWO, subtest(), B[0]),
        # A subtest of no test, or after its test has ended.
        (COLLECTED, subtest(nodeid="t::b"), *PASSING[1:]),
        (*PASSING, subtest()),
        # Fields of the wrong type.
        ({"event": "collected", "nodeids": {"t::a": 1}}, *PASSING[1:]),
        ({"event": "collected", "nodeids": "t"}, *PASSING[1:]),
        ({"event": "collected", "nodeids": [1]},),
        (COLLECTED, {**PASSING[1], "xfail": None}, *PASSING[2:]),
        (COLLECTED, {**PASSING[1], "xfail": 0}, *PASSING[2:]),
        (COLLECTED, {**subtest(), "xfail": None}, *PASSING[1:]),
        (COLLECTED, {**PASSING[1], "nodeid": ["t::a"]}, *PASSING[2:]),
        (COLLECTED, {**PASSING[1], "outcome": None}, *PASSING[2:]),
        ({"event": "collect_error", "nodeid": None}, *PASSING),
    ],
)
def test_messages_the_recorder_cannot_send(body: tuple[dict[str, Any], ...]) -> None:
    assert result.classify(result.Observed(0), messages(*body)).kind == "unobserved"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b'"seq": 0', b'"seq": false'),
        (b'"seq": 1', b'"seq": true'),
        (b'"seq": 2', b'"seq": 2.0'),
        (b'"exitstatus": 0', b'"exitstatus": false'),
        (b'"exitstatus": 0', b'"exitstatus": 0.0'),
    ],
)
def test_numbers_must_be_integers(old: bytes, new: bytes) -> None:
    sent = messages(*PASSING).replace(old, new)
    assert result.classify(result.Observed(0), sent).kind == "unobserved"


def test_exit_3_with_a_complete_report_is_a_pytest_error() -> None:
    sent = messages(*PASSING, status=3)
    assert result.classify(result.Observed(3), sent).kind == "pytest_error"


@pytest.mark.parametrize(
    ("status", "sent"),
    [
        (0, b""),
        (0, b"not json\n"),
        (0, b"[1]\n[2]\n"),
        (1, messages(*PASSING)),
        (0, messages(*PASSING, status=1)),
        (1, messages(*PASSING, status=1)),
        (0, messages(COLLECTED, phase("setup"), phase("call", "failed"), phase("teardown"))),
        (0, messages(*PASSING, COLLECTED)),
        (0, messages(*PASSING, phase("call"))),
        (0, messages(COLLECTED, phase("call"), phase("setup"), phase("teardown"))),
        (0, messages(COLLECTED, phase("setup"), phase("call"))),
        (0, messages(COLLECTED, phase("setup", "skipped"), phase("call"), phase("teardown"))),
        (0, messages(*PASSING, phase("setup", nodeid="t::b"))),
        (0, messages(phase("setup"), COLLECTED)),
        (0, messages()),
        (0, messages({"event": "collected", "nodeids": []})),
        (0, messages({"event": "collected", "nodeids": ["t::a", "t::a"]})),
        (5, messages(*PASSING, status=5)),
        (0, messages(*PASSING).replace(b'"seq": 2', b'"seq": 1')),
    ],
)
def test_incomplete_or_inconsistent_messages(status: int, sent: bytes) -> None:
    assert result.classify(result.Observed(status), sent).kind == "unobserved"


def failed(*tests: str) -> Any:
    return result.Run("failed", frozenset(tests))


def test_a_kill_needs_one_test_failing_in_all_runs_and_passing_runs() -> None:
    ran = result.Run("passed", passed=frozenset({f"{FILE}::test_one", f"{FILE}::test_two"}))
    passed = [ran] * 3
    one = failed(f"{FILE}::test_one", f"{FILE}::test_two")
    assert result.is_kill(FILE, [one, failed(f"{FILE}::test_one"), one], passed)
    assert not result.is_kill(FILE, [one, failed(f"{FILE}::test_three"), one], passed)
    assert not result.is_kill(FILE, [failed("test_old.py::a")] * 3, passed)
    assert not result.is_kill(FILE, [one, one, result.Run("timeout")], passed)
    assert not result.is_kill(FILE, [one] * 3, [*passed[:2], result.Run("not_passed")])
    assert not result.is_kill(FILE, [one] * 2, passed)
    assert not result.is_kill(FILE, [one] * 3, passed[:2])
    # A test that the original never ran has not been shown to pass on it.
    assert not result.is_kill(FILE, [failed(f"{FILE}::test_three")] * 3, passed)
