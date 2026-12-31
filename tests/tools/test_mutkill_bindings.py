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


def run(
    tmp_path: Path, source: str, conftest: str = "", module: str = UNDER_TEST, target: str = ""
) -> tuple[str, set[str]]:
    """What a run of ``source`` counts as, and the names seen rebound."""
    # under_test.py matches pytest's default *_test.py, and would be imported rewritten.
    (tmp_path / "pytest.ini").write_text("[pytest]\npython_files = test_*.py\n", encoding="utf-8")
    (tmp_path / "other.py").write_text("BLANKS = (' ',)\n", encoding="utf-8")
    (tmp_path / "under_test.py").write_text(module, encoding="utf-8")
    (tmp_path / "conftest.py").write_text(conftest, encoding="utf-8")
    (tmp_path / FILE).write_text(source, encoding="utf-8")
    pipe = tmp_path / "pipe"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST", "COV_"))}
    env["PYTHONPATH"] = os.pathsep.join((str(HERE), str(tmp_path)))
    # The installed plugins are not what is tested, and loading them under the watcher, which
    # runs at every instruction, took most of each run (#740).
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["MUTKILL_MODULE"] = str(tmp_path / (target or "under_test.py"))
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
        (
            body(
                "code = compile(open(mod.__file__).read(), 'elsewhere', 'exec')",
                "exec(code, vars(mod))",
            ),
            "<module body>",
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
        "the body compiled under another name",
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
        [{"event": "bindings", "intact": True, "loaded": True}, {"event": "rebound", "name": "L"}],
        [{"event": "bindings", "intact": True}],
    ],
    ids=["no word", "not whole", "not a flag", "not the last", "no word on the import"],
)
def test_a_run_not_watched_to_the_end_is_unobserved(tail: list[dict[str, Any]]) -> None:
    whole = [{"event": "start"}, *tail, {"event": "finish", "exitstatus": 5}]
    whole.insert(1, {"event": "collected", "nodeids": []})
    sent = b"".join(json.dumps({"seq": n, **m}).encode() + b"\n" for n, m in enumerate(whole))
    assert result.classify(result.Observed(5), sent).kind == "unobserved"


@pytest.mark.parametrize(
    "init",
    [
        "helper.touch()",
        "helper.touch()\nLIMIT = 1",
        "def build():\n    helper.touch()\n\nbuild()",
    ],
    ids=["from a call", "put back before the import ends", "from the module's own function"],
)
def test_a_rebinding_during_the_import_is_seen(tmp_path: Path, init: str) -> None:
    (tmp_path / "helper.py").write_text(
        "import sys\n\ndef touch():\n    sys.modules['under_test'].LIMIT = 9\n", encoding="utf-8"
    )
    module = f"import helper\n\nLIMIT = 1\n{init}\n"
    assert run(tmp_path, body("mod.LIMIT"), module=module) == ("rebound", {"LIMIT"})


def test_a_first_binding_by_other_code_is_seen(tmp_path: Path) -> None:
    (tmp_path / "helper.py").write_text(
        "import sys\n\ndef touch():\n    sys.modules['under_test'].LIMIT = 9\n", encoding="utf-8"
    )
    module = "import helper\n\ndef limit():\n    global LIMIT\n    return LIMIT\n\nhelper.touch()\n"
    assert run(tmp_path, body("mod.limit()"), module=module) == ("rebound", {"LIMIT"})


def test_the_import_may_take_every_name_of_another(tmp_path: Path) -> None:
    (tmp_path / "helper.py").write_text("LIMIT = 2\nBLANKS = ()\n", encoding="utf-8")
    module = "BLANKS = None\nfrom helper import *\n"
    assert run(tmp_path, body("assert mod.LIMIT == 2"), module=module) == ("passed", set())


def test_the_import_may_bind_a_name_again(tmp_path: Path) -> None:
    module = (
        "LIMIT = 1\nLIMIT += 1\n\n"
        "class Config:\n    LIMIT = 5\n\n"
        "for LIMIT in (2, 3):\n    pass\n\n"
        "def grow():\n    global LIMIT\n    LIMIT += 1\n\n"
        "grow()\n"
    )
    assert run(tmp_path, body("assert mod.LIMIT == 4"), module=module) == ("passed", set())


@pytest.mark.parametrize("target", ["nothing.py", "other.py"], ids=["no such file", "not it"])
def test_a_run_that_never_imports_the_module_does_not_pass(tmp_path: Path, target: str) -> None:
    source = "def test_a():\n    pass\n"
    assert run(tmp_path, source, target=target) == ("unobserved", set())


def test_a_failed_import_still_says_how(tmp_path: Path) -> None:
    assert run(tmp_path, body("pass"), module="LIMIT = 1\nraise KeyError\n")[0] == "test_error"


def test_a_write_beside_another_thread_is_unobserved(tmp_path: Path) -> None:
    source = body(
        "import threading",
        "done = threading.Event()",
        "t = threading.Thread(target=done.wait)",
        "t.start()",
        "mod.bump()",
        "done.set()",
        "t.join()",
    )
    assert run(tmp_path, source)[0] == "unobserved"


def test_rebinding_from_several_threads_is_reported(tmp_path: Path) -> None:
    source = body(
        "import threading, warnings",
        "def work():",
        "    for i in range(20):",
        "        mod.LIMIT = i + 2",
        "        warnings.warn('x')",
        "ts = [threading.Thread(target=work) for _ in range(4)]",
        "[t.start() for t in ts]",
        "[t.join() for t in ts]",
    )
    assert run(tmp_path, source) == ("rebound", {"LIMIT"})


def test_work_after_session_finish_is_watched(tmp_path: Path) -> None:
    conftest = (
        "import pytest, under_test\n\n"
        "@pytest.hookimpl(wrapper=True)\n"
        "def pytest_sessionfinish(session):\n"
        "    yield\n"
        "    under_test.LIMIT = 9\n"
    )
    assert run(tmp_path, body("pass"), conftest=conftest) == ("rebound", {"LIMIT"})


@pytest.mark.parametrize(
    ("init", "name"),
    [
        ("helper.touch('__all__')", "__all__"),
        (
            "def doc():\n    global __doc__\n    return __doc__\n\nhelper.touch('__doc__')",
            "__doc__",
        ),
    ],
    ids=["a dunder the application reads", "a dunder a global statement names"],
)
def test_a_dunder_bound_by_other_code_is_seen(tmp_path: Path, init: str, name: str) -> None:
    (tmp_path / "helper.py").write_text(
        "import sys\n\ndef touch(name):\n    setattr(sys.modules['under_test'], name, 'x')\n",
        encoding="utf-8",
    )
    module = f"import helper\n\n{init}\n"
    assert run(tmp_path, body("pass"), module=module) == ("rebound", {name})


def test_the_interpreter_may_bind_its_own_dunders(tmp_path: Path) -> None:
    module = "import warnings\n\nLIMIT: int = 1\nwarnings.warn('x')\n"
    assert run(tmp_path, body("assert mod.LIMIT == 1"), module=module) == ("passed", set())


@pytest.mark.parametrize(
    "call",
    ["runpy.run_path(os.environ['MUTKILL_MODULE'])", "runpy.run_module('under_test')"],
    ids=["by path", "by name"],
)
def test_running_the_file_is_not_importing_it(tmp_path: Path, call: str) -> None:
    source = f"import os, runpy\n\ndef test_a():\n    {call}\n"
    assert run(tmp_path, source) == ("unobserved", set())


def test_a_change_just_before_the_import_ends_is_seen() -> None:
    bindings = load("mutkill_bindings_handoff", HERE / "bindings.py")
    watcher = bindings.Watcher("under_test.py")
    # As if another thread wrote after the last check of the import.
    watcher.namespace, watcher.before = {"LIMIT": 9}, {"LIMIT": 1}
    watcher.loading = compile("", "under_test.py", "exec")
    watcher._snapshot()
    assert list(watcher.rebound) == ["LIMIT"]


@pytest.mark.parametrize(
    "first",
    [
        "runpy.run_path(os.environ['MUTKILL_MODULE'])",
        "exec(compile(open(os.environ['MUTKILL_MODULE']).read(), 'elsewhere', 'exec'), {})",
    ],
    ids=["by path", "under another name"],
)
def test_a_run_of_the_file_before_its_import_does_not_pass(tmp_path: Path, first: str) -> None:
    source = f"import os, runpy\n\ndef test_a():\n    {first}\n    import under_test\n"
    assert run(tmp_path, source) == ("unobserved", set())
