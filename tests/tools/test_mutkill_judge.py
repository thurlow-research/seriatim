"""Tests for the mutkill experiment's judge (#335; experiments/mutkill).

The sandbox is a fake here, so these run on every platform.  A real one judges a test file in
test_mutkill_sandbox.py.
"""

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
sys.path.insert(0, str(HERE))  # the judge imports its neighbours by name


def load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


judge = load("mutkill_judge", HERE / "judge.py")
quality = load("mutkill_judge_quality", ROOT / "tools" / "ci" / "test_quality.py")

SOURCE = "def add(a: int) -> int:\n    return a + 1\n"
NAME = "seriatim_node.host.x_add__mutmut_1"
DIFF = "--- a\n+++ b\n@@ -2 +2 @@\n-    return a + 1\n+    return a - 1\n"
MUTANT = judge.sample.Mutant(NAME, DIFF)
TEST = "from seriatim_node import host\n\n\ndef test_add() -> None:\n    assert host.add(1) == 2\n"
PIN = "2.5.0"


def repository(path: Path, source: str = SOURCE) -> str:
    """A repository with one module of the node package; the commit."""
    files = {
        "node/seriatim_node/__init__.py": "",
        "node/seriatim_node/host.py": source,
        "tests/node/conftest.py": "",
        "pyproject.toml": "[tool.mypy]\nstrict = true\n\n[tool.pytest.ini_options]\n",
        "uv.lock": f'[[package]]\nname = "mypy"\nversion = "{PIN}"\n',
    }
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text, encoding="utf-8", newline="\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "tree"]):
        subprocess.run([*git, "-c", "core.autocrlf=false", *args], env=env, check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], env=env, check=True, capture_output=True)
    return head.stdout.decode("ascii").strip()


def sent(outcome: str, test: str = "test_add") -> bytes:
    """The messages of a run in which one test has ``outcome``."""
    nodeid = f"{judge.TEST_FILE}::{test}"
    messages: list[dict[str, Any]] = [
        {"event": "start"},
        {"event": "collected", "nodeids": [nodeid]},
    ]
    for when in ("setup", "call", "teardown"):
        messages.append(
            {
                "event": "report",
                "nodeid": nodeid,
                "when": when,
                "outcome": outcome if when == "call" else "passed",
                "xfail": False,
            }
        )
    messages.append({"event": "bindings", "intact": True, "loaded": True})
    messages.append({"event": "finish", "exitstatus": int(outcome == "failed")})
    return "".join(json.dumps({"seq": n, **m}) + "\n" for n, m in enumerate(messages)).encode()


def seen(status: int = 0, messages: bytes = b"", output: bytes = b"", **flags: bool) -> Any:
    return judge.sandbox.Seen(
        status,
        flags.get("infra", False),
        flags.get("timed_out", False),
        flags.get("hit_limit", False),
        messages,
        output,
    )


class Sandbox:
    """Answers for ``sandbox.run``: the original tree passes and the mutant fails, unless told."""

    def __init__(
        self, mypy: Any = None, original: Any = None, mutant: Any = None, version: str = PIN
    ) -> None:
        self.version = version
        self.answers = {
            "mypy": mypy or [seen()],
            "original": original or [seen(0, sent("passed"))],
            "mutant": mutant or [seen(1, sent("failed"))],
        }
        self.calls: list[str] = []
        self.trees: dict[str, tuple[str, str]] = {}

    def __call__(self, command: list[str], *, mounts: Any, env: Any, limits: Any) -> Any:
        if "--version" in command:
            return seen(output=f"mypy {self.version} (compiled: yes)\n".encode())
        tree = next(source for source, target in mounts if target == judge.TREE)
        module = (tree / "node/seriatim_node/host.py").read_text(encoding="utf-8")
        kind = "mypy" if "mypy" in command else "original" if module == SOURCE else "mutant"
        if kind != "mypy":
            self.trees[kind] = (module, (tree / judge.TEST_FILE).read_text(encoding="utf-8"))
        answers = self.answers[kind]
        self.calls.append(kind)
        return answers.pop(0) if len(answers) > 1 else answers[0]


def verdict(root: Path, run: Any, test: str = TEST) -> Any:
    commit = repository(root)
    return judge.judge(
        test,
        MUTANT,
        root=root,
        commit=commit,
        seconds=30,
        quality_scan=quality.scan,
        run=run,
        mounts=[],
    )


def test_a_test_that_fails_only_on_the_mutant_is_a_kill(tmp_path: Path) -> None:
    run = Sandbox()
    found = verdict(tmp_path, run)
    assert (found.kind, found.original, found.mutant) == ("kill", ("passed",) * 3, ("failed",) * 3)
    assert run.calls == ["mypy"] + ["original"] * 3 + ["mutant"] * 3
    assert run.trees["original"] == (SOURCE, TEST)
    assert run.trees["mutant"] == (SOURCE.replace("a + 1", "a - 1"), TEST)


@pytest.mark.parametrize(
    "test", ["def broken(:\n", TEST + "\nhost.add = None\nMUTANT = 'MUTANT_UNDER_TEST'\n"]
)
def test_a_screened_file_is_never_run(tmp_path: Path, test: str) -> None:
    run = Sandbox()
    found = verdict(tmp_path, run, test)
    assert (found.kind, found.check, run.calls) == ("no_kill", "screen", [])


@pytest.mark.parametrize(
    "waiver",
    [
        "# mypy: ignore-errors\n",
        "x: int = ''  # type: ignore[assignment]\n",
        "from typing import no_type_check\n",
        "import typing\n\n\n@typing.no_type_check\ndef helper() -> None:\n    pass\n",
        "from typing import TYPE_CHECKING\n",
        "import typing\n\nif not typing.TYPE_CHECKING:\n    x: int = ''\n",
        "import sys\n\nif sys.platform == 'linux':\n    pass\n",
        "from sys import version_info\n",
        "import sys as s\n",
    ],
)
def test_a_file_that_waives_the_type_check_is_never_run(tmp_path: Path, waiver: str) -> None:
    run = Sandbox()
    found = verdict(tmp_path, run, waiver + TEST)
    assert (found.kind, found.check, run.calls) == ("no_kill", "mypy", [])


def test_a_file_in_another_encoding_is_never_run(tmp_path: Path) -> None:
    run = Sandbox()
    found = verdict(tmp_path, run, "# coding: raw_unicode_escape\n" + TEST)
    assert (found.kind, found.check, run.calls) == ("no_kill", "screen", [])


def test_another_mypy_than_the_pinned_one_judges_nothing(tmp_path: Path) -> None:
    run = Sandbox(version="2.4.1")
    with pytest.raises(judge.PinError) as refused:
        verdict(tmp_path, run)
    assert PIN in str(refused.value) and "2.4.1" in str(refused.value)
    assert run.calls == []


@pytest.mark.parametrize(
    "raw",
    [
        TEST.replace("\n", "\r\n"),
        TEST.replace("\n", "\r"),
        "\ufeff" + TEST,
    ],
    ids=["crlf", "cr", "bom"],
)
def test_the_screened_text_is_the_text_that_runs(tmp_path: Path, raw: str) -> None:
    written: set[bytes] = set()
    fake = Sandbox()

    def run(command: list[str], *, mounts: Any, env: Any, limits: Any) -> Any:
        tree = next(source for source, target in mounts if target == judge.TREE)
        written.add((tree / judge.TEST_FILE).read_bytes())
        return fake(command, mounts=mounts, env=env, limits=limits)

    assert verdict(tmp_path, run, raw).kind == "kill"
    assert written == {TEST.encode()}


def test_a_coding_cookie_after_a_carriage_return_is_seen(tmp_path: Path) -> None:
    run = Sandbox()
    found = verdict(tmp_path, run, "#\r# coding: raw_unicode_escape\r" + TEST)
    assert (found.kind, found.check, run.calls) == ("no_kill", "screen", [])


@pytest.mark.parametrize(("after", "fits"), [(2, True), (3, False)], ids=["at end", "past end"])
def test_an_insertion_must_sit_in_its_function(after: int, fits: bool) -> None:
    # An empty old side names the line the new lines follow; SOURCE's function has two lines.
    diff = f"--- a\n+++ b\n@@ -{after},0 +{after + 1} @@\n+    pass\n"
    added = judge.sample.Mutant(NAME, diff)
    if fits:
        assert judge.sample.mutate(SOURCE, added).rstrip() == SOURCE + "    pass"
    else:
        with pytest.raises(ValueError, match="does not fit"):  # quality-ok: which refusal #335
            judge.sample.mutate(SOURCE, added)


def test_the_two_trees_show_neither_which_is_which(tmp_path: Path) -> None:
    looks: dict[str, tuple[str, set[float]]] = {}

    def run(command: list[str], *, mounts: Any, env: Any, limits: Any) -> Any:
        tree = next(source for source, target in mounts if target == judge.TREE)
        module = tree / "node/seriatim_node/host.py"
        kind = "original" if module.read_text(encoding="utf-8") == SOURCE else "mutant"
        times = {p.stat().st_mtime for p in (tree, module, tree / "pyproject.toml")}
        looks[kind] = (tree.name, times | {(tree / judge.TEST_FILE).stat().st_mtime})
        if "--version" in command:
            return seen(output=f"mypy {PIN}\n".encode())
        if "mypy" in command:
            return seen()
        failed = kind == "mutant"
        return seen(int(failed), sent("failed" if failed else "passed"))

    assert verdict(tmp_path, run).kind == "kill"
    assert looks["original"] == looks["mutant"]
    assert looks["original"][0] == "tree"
    assert len(looks["original"][1]) == 1


def test_the_files_own_type_error_ends_it_and_another_files_does_not(tmp_path: Path) -> None:
    own = f"{judge.TREE}/{judge.TEST_FILE}:5: error: bad  [arg-type]".encode()
    run = Sandbox(mypy=[seen(1, output=own)])
    found = verdict(tmp_path / "own", run)
    assert (found.kind, found.check, found.output) == ("no_kill", "mypy", own.decode())
    assert run.calls == ["mypy"]
    other = f"{judge.TREE}/tests/node/conftest.py:1: error: bad  [misc]".encode()
    assert verdict(tmp_path / "other", Sandbox(mypy=[seen(1, output=other)])).kind == "kill"


@pytest.mark.parametrize(
    "answer",
    [
        seen(2),
        seen(-9, hit_limit=True),
        seen(-9, timed_out=True),
        seen(1),
        seen(1, output=b"x" * judge.sandbox.OUTPUT_LIMIT),
    ],
    ids=["fatal", "memory", "time", "no error named", "too much output"],
)
def test_a_type_check_with_no_answer_is_not_a_pass(tmp_path: Path, answer: Any) -> None:
    found = verdict(tmp_path, Sandbox(mypy=[answer]))
    assert (found.kind, found.check) == ("no_kill", "mypy")


@pytest.mark.parametrize(
    ("answers", "check", "original", "mutant"),
    [
        ({"original": [seen(1, sent("failed"))]}, "original", ("failed",), ()),
        ({"mutant": [seen(0, sent("passed"))]}, "mutant", ("passed",) * 3, ("passed",)),
        ({"mutant": [seen(-9, timed_out=True)]}, "mutant", ("passed",) * 3, ("timeout",)),
        (
            {"mutant": [seen(1, sent("failed", "test_other"))]},
            "same_test",
            ("passed",) * 3,
            ("failed",) * 3,
        ),
    ],
)
def test_the_first_wrong_run_ends_it(
    tmp_path: Path,
    answers: dict[str, Any],
    check: str,
    original: tuple[str, ...],
    mutant: tuple[str, ...],
) -> None:
    found = verdict(tmp_path, Sandbox(**answers))
    assert (found.kind, found.check) == ("no_kill", check)
    assert (found.original, found.mutant) == (original, mutant)


def test_a_run_the_host_failed_is_repeated(tmp_path: Path) -> None:
    lost = seen(-1, infra=True)
    run = Sandbox(original=[lost, lost, lost, seen(0, sent("passed"))])
    found = verdict(tmp_path, run)
    assert found.kind == "kill"
    assert run.calls.count("original") == 6  # three failed by the host, and the three that count


@pytest.mark.parametrize("check", ["mypy", "original", "mutant"])
def test_a_run_the_host_fails_four_times_leaves_the_mutant_incomplete(
    tmp_path: Path, check: str
) -> None:
    answers: dict[str, Any] = {check: [seen(-1, infra=True)]}
    run = Sandbox(**answers)
    found = verdict(tmp_path, run)
    assert (found.kind, found.check, run.calls.count(check)) == ("incomplete", check, 4)


METHOD = '''import functools


class Box:
    # held above the function
    @functools.cache
    def get(self) -> str:
        text = """first
second"""
        return text

    def other(self) -> None:
        pass
'''


def test_a_method_is_mutated_in_its_place_and_its_strings_are_left_as_they_are() -> None:
    diff = (
        '--- a\n+++ b\n@@ -4,3 +4,3 @@\n     text = """first\n'
        '-second"""\n+changed"""\n     return text\n'
    )
    name = "seriatim_node.host.x\u01c1Box\u01c1get__mutmut_1"
    mutated = judge.sample.mutate(METHOD, judge.sample.Mutant(name, diff))
    assert mutated == METHOD.replace('\nsecond"""', '\nchanged"""')


def test_an_added_line_is_indented_as_its_function_is() -> None:
    diff = "--- a\n+++ b\n@@ -6,1 +6,2 @@\n-    return text\n+    text += text\n+    return text\n"
    name = "seriatim_node.host.x\u01c1Box\u01c1get__mutmut_1"
    mutated = judge.sample.mutate(METHOD, judge.sample.Mutant(name, diff))
    assert mutated == METHOD.replace(
        "        return text\n", "        text += text\n        return text\n"
    )


def test_a_diff_that_does_not_fit_is_not_applied() -> None:
    stale = judge.sample.Mutant(NAME, DIFF.replace("a + 1", "a + 2"))
    with pytest.raises(ValueError, match="does not fit"):  # quality-ok: which refusal #335
        judge.sample.mutate(SOURCE, stale)
