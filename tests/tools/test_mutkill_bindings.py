"""Tests that the mutkill experiment sees a rebinding in a running test (#335)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parents[2] / "experiments" / "mutkill"
FILE = "test_new.py"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the harness passes the pipe by descriptor"
)


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


result = load("mutkill_result_for_bindings", HERE / "result.py")

UNDER_TEST = """\
from other import BLANKS

LIMIT = 1
_count = 0


def bump():
    global _count, _late
    _count += 1
    _late = [_count]
    del _late


def counted():
    yield bump()


def call(fake):
    fake()
    return LIMIT


def fails(fake):
    try:
        fake()
        raise KeyError
    finally:
        pass
"""
HEAD = "import importlib, sys\nimport under_test as mod\n\n"


def run(tmp_path: Path, source: str, conftest: str = "") -> tuple[str, set[str]]:
    """What a run of ``source`` counts as, and the names seen rebound."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("BLANKS = (' ',)\n", encoding="utf-8")
    (tmp_path / "under_test.py").write_text(UNDER_TEST, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    (tmp_path / FILE).write_text(source, encoding="utf-8")
    pipe = tmp_path / "pipe"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST", "COV_"))}
    env["PYTHONPATH"] = os.pathsep.join((str(HERE), str(tmp_path)))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["MUTKILL_MODULE"] = str(tmp_path / "under_test.py")
    with pipe.open("wb") as sink:
        env["MUTKILL_PIPE_FD"] = str(sink.fileno())
        command = [sys.executable, "-m", "pytest", "-p", "recorder", "-p", "no:cacheprovider", FILE]
        done = subprocess.run(
            command, cwd=tmp_path, env=env, pass_fds=(sink.fileno(),), capture_output=True
        )
    sent = pipe.read_bytes()
    names = {m["name"] for m in map(json.loads, sent.splitlines()) if m["event"] == "rebound"}
    return result.classify(result.Observed(done.returncode), sent).kind, names


def body(*lines: str) -> str:
    return HEAD + "def test_a():\n" + "".join(f"    {line}\n" for line in lines)


@pytest.mark.parametrize(
    ("source", "name"),
    [
        (body("d = vars(mod)", "d['LIMIT'] = 9"), "LIMIT"),
        (body("mod.BLANKS = ()"), "BLANKS"),
        (body("mod.call(lambda: setattr(mod, 'LIMIT', 9))"), "LIMIT"),
        (body("mod.LIMIT = 9", "mod.LIMIT = 1"), "LIMIT"),
        (body("mod.LIMIT, mod.LIMIT = 9, 1"), "LIMIT"),
        (body("vars(mod).update(_count=5)"), "_count"),
        (body("mod._late = 1"), "_late"),
        (body("del mod.LIMIT"), "LIMIT"),
        (
            body(
                "def fake():",
                "    mod.LIMIT = 9",
                "try:",
                "    mod.fails(fake)",
                "except KeyError:",
                "    mod.LIMIT = 1",
            ),
            "LIMIT",
        ),
        (
            body(
                "import threading",
                "t = threading.Thread(target=setattr, args=(mod, 'LIMIT', 9))",
                "t.start()",
                "t.join()",
            ),
            "LIMIT",
        ),
        (body("importlib.reload(mod)"), "<module body>"),
        (body("del sys.modules['under_test']", "import under_test"), "<module body>"),
        (
            body(
                "ns = {'__name__': 'copy'}",
                "exec(open(mod.__file__).read(), ns)",
                "ns['call'](int)",
            ),
            "<copy>",
        ),
        (
            body(
                "import types",
                "types.FunctionType(mod.call.__code__, {**vars(mod), 'LIMIT': 9})(int)",
            ),
            "<copy>",
        ),
    ],
    ids=[
        "a namespace alias",
        "imported data",
        "a fake the module calls",
        "undone before the test ends",
        "undone in one statement",
        "a native write",
        "a name only a global statement binds",
        "a delete",
        "a path that leaves by an exception",
        "another thread",
        "a reload",
        "a second import",
        "the source run again elsewhere",
        "a function given other globals",
    ],
)
def test_a_rebinding_is_seen(tmp_path: Path, source: str, name: str) -> None:
    kind, names = run(tmp_path, source)
    assert kind == "rebound"
    assert name in names


def test_the_module_may_write_its_own_globals(tmp_path: Path) -> None:
    source = body("mod.bump()", "list(mod.counted())", "assert mod._count == 2")
    assert run(tmp_path, source) == ("passed", set())


def test_a_name_that_holds_code_may_be_patched(tmp_path: Path) -> None:
    assert run(tmp_path, body("mod.bump = len", "mod.importlib = None")) == ("passed", set())


def test_a_module_a_conftest_imports_is_still_watched(tmp_path: Path) -> None:
    source = body("mod.LIMIT = 9")
    assert run(tmp_path, source, conftest="import under_test\n") == ("rebound", {"LIMIT"})


@pytest.mark.parametrize(
    "lines",
    [
        ("sys.monitoring.set_events(4, 0)",),
        ("sys.monitoring.free_tool_id(4)",),
        ("sys.monitoring.register_callback(4, sys.monitoring.events.INSTRUCTION, None)",),
    ],
    ids=["events off", "tool freed", "a callback dropped"],
)
def test_monitoring_left_off_is_unobserved(tmp_path: Path, lines: tuple[str, ...]) -> None:
    assert run(tmp_path, body(*lines))[0] == "unobserved"


@pytest.mark.parametrize(
    "tail",
    [
        [],
        [{"event": "bindings", "intact": False}],
        [{"event": "bindings", "intact": 1}],
        [{"event": "bindings", "intact": True}, {"event": "rebound", "name": "LIMIT"}],
    ],
    ids=["no word", "not whole", "not a flag", "not the last"],
)
def test_a_run_not_watched_to_the_end_is_unobserved(tail: list[dict[str, Any]]) -> None:
    whole = [{"event": "start"}, *tail, {"event": "finish", "exitstatus": 5}]
    whole.insert(1, {"event": "collected", "nodeids": []})
    sent = b"".join(json.dumps({"seq": n, **m}).encode() + b"\n" for n, m in enumerate(whole))
    assert result.classify(result.Observed(5), sent).kind == "unobserved"
