"""Whether one generated test file kills one mutant (#335; README.md, "A valid kill").

``judge`` screens the file, type checks it, then runs it on the original and on the mutant, each
3 times, each run in the sandbox.  It stops at the first check that fails.  Linux only.
"""

from __future__ import annotations

import ast
import io
import re
import shutil
import sys
import tarfile
import tempfile
import tokenize
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import result
import sample
import sandbox
import screen

TREE = "/work/tree"  # the repository in the sandbox, read only
HARNESS = "/work/harness"  # the recorder's two files, and nothing else of the harness
TEST_FILE = "tests/node/test_mutkill_kill.py"
RECORDER = ("recorder.py", "bindings.py")
MYPY_DIRS = ("tests/node", "node")
RETRIES = 3  # repeats of a run the host failed, before the mutant is incomplete
MYPY_SECONDS = 600.0
WAIVER_RE = re.compile(r"#\s*(type\s*:\s*ignore|mypy\s*:)")

Run = Callable[..., sandbox.Seen]


@dataclass(frozen=True)
class Verdict:
    """``kind`` is ``kill``, ``no_kill`` or ``incomplete``.

    ``check`` names what decided a ``no_kill`` or ``incomplete``: ``screen``, ``mypy``,
    ``original``, ``mutant`` or ``same_test``.  ``output`` is that check's, for a retry's feedback.
    """

    kind: str
    check: str = ""
    output: str = ""
    findings: tuple[screen.Finding, ...] = ()
    original: tuple[str, ...] = ()  # each run's kind, in order
    mutant: tuple[str, ...] = ()


def archive(root: Path, commit: str, into: Path) -> None:
    """A fresh copy of the repository as ``commit`` holds it."""
    packed = sample._git(root, "archive", "--format=tar", commit)
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        tar.extractall(into, filter="data")


def module_path(module: str) -> str:
    return f"node/seriatim_node/{module}.py"


def waivers(test_source: str) -> list[int]:
    """The lines that tell mypy not to check: a passing type check would then mean nothing.

    The file must parse.
    """
    tokens = tokenize.generate_tokens(io.StringIO(test_source, newline=None).readline)
    found = {
        t.start[0] for t in tokens if t.type == tokenize.COMMENT and WAIVER_RE.search(t.string)
    }
    for node in ast.walk(ast.parse(test_source)):
        if isinstance(node, ast.alias):
            name: str | None = node.name
        else:
            name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
        if name == "no_type_check":
            found.add(getattr(node, "lineno", 0))
    return sorted(found)


def _source_of(tree: Path) -> screen.SourceOf:
    def read(dotted: str) -> str | None:
        path = tree / "node" / Path(*dotted.split("."))
        for found in (path.with_suffix(".py"), path / "__init__.py"):
            if not dotted.endswith(".__init__") and found.is_file():
                return found.read_text(encoding="utf-8")
        path = path.with_suffix(".py")
        return path.read_text(encoding="utf-8") if path.is_file() else None

    return read


def judge(
    test_source: str,
    mutant: sample.Mutant,
    *,
    root: Path,
    commit: str,
    seconds: float,
    quality_scan: Callable[[str], list[screen.Finding]],
    run: Run,
    mounts: Sequence[tuple[Path, str]] | None = None,
) -> Verdict:
    """The verdict on ``test_source`` against ``mutant`` of ``commit``.

    ``seconds`` is the time limit of one test run.  ``run`` is ``sandbox.run`` with its cgroups
    bound.  A sandbox that cannot be built raises ``sandbox.SandboxError``.
    """
    module = sample.module_of(mutant.name)
    with tempfile.TemporaryDirectory() as scratch:
        original, mutated, harness = (Path(scratch) / n for n in ("original", "mutant", "harness"))
        archive(root, commit, original)
        source = (original / module_path(module)).read_text(encoding="utf-8")
        try:
            found = screen.screen(
                test_source,
                f"seriatim_node.{module}",
                source,
                quality_scan,
                _source_of(original),
            )
        except (SyntaxError, ValueError, RecursionError) as error:
            return Verdict("no_kill", "screen", f"the file does not parse: {error}")
        if found:
            lines = "\n".join(f"line {line}: {rule}" for line, rule in found)
            return Verdict("no_kill", "screen", lines, tuple(found))
        waived = waivers(test_source)
        if waived:
            lines = "\n".join(f"line {line}: a type check waiver" for line in waived)
            return Verdict("no_kill", "mypy", lines)
        shutil.copytree(original, mutated, symlinks=True)
        (mutated / module_path(module)).write_text(sample.mutate(source, mutant), encoding="utf-8")
        for tree in (original, mutated):
            (tree / TEST_FILE).write_text(test_source, encoding="utf-8")
        harness.mkdir()
        for name in RECORDER:
            shutil.copy(Path(__file__).resolve().parent / name, harness / name)
        shown = sandbox.interpreter_mounts() if mounts is None else list(mounts)
        start = partial(_start, run, shown, harness, module)

        typed = start(original, _mypy_command(), seconds=MYPY_SECONDS)
        if typed is None:
            return Verdict("incomplete", "mypy")
        failed = _type_errors(typed)
        if failed is not None:
            return Verdict("no_kill", "mypy", failed)

        runs: dict[str, list[result.Run]] = {"original": [], "mutant": []}
        for check, tree, wanted in (
            ("original", original, "passed"),
            ("mutant", mutated, "failed"),
        ):
            while len(runs[check]) < result.RUNS:
                seen = start(tree, _pytest_command(), seconds=seconds)
                one = result.Run("infra") if seen is None else _classify(seen)
                runs[check].append(one)
                if one.kind != wanted:
                    kind = "incomplete" if one.kind == "infra" else "no_kill"
                    output = "" if seen is None else seen.output.decode("utf-8", "replace")
                    return _verdict(kind, check, f"{one.kind}\n{output}", runs)
        if not result.is_kill(TEST_FILE, runs["mutant"], runs["original"]):
            return _verdict("no_kill", "same_test", "no one test fails and passes each time", runs)
        return _verdict("kill", "", "", runs)


def _verdict(kind: str, check: str, output: str, runs: dict[str, list[result.Run]]) -> Verdict:
    return Verdict(
        kind,
        check,
        output,
        original=tuple(one.kind for one in runs["original"]),
        mutant=tuple(one.kind for one in runs["mutant"]),
    )


def _start(
    run: Run,
    mounts: list[tuple[Path, str]],
    harness: Path,
    module: str,
    tree: Path,
    command: list[str],
    *,
    seconds: float,
) -> sandbox.Seen | None:
    """One run, repeated while the host fails it; None if it still does after ``RETRIES``."""
    env = {
        "CI": "true",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": f"{HARNESS}:{TREE}/node",
        "MYPYPATH": ":".join(f"{TREE}/{d}" for d in MYPY_DIRS),
        "MUTKILL_MODULE": f"{TREE}/{module_path(module)}",
    }
    for _ in range(1 + RETRIES):
        seen = run(
            command,
            mounts=[*mounts, (tree, TREE), (harness, HARNESS)],
            env=env,
            limits=sandbox.Limits(seconds=seconds),
        )
        if not seen.infra:
            return seen
    return None


def _mypy_command() -> list[str]:
    return [
        sys.executable,
        "-m",
        "mypy",
        "--config-file",
        f"{TREE}/pyproject.toml",
        "--explicit-package-bases",
        "--no-error-summary",
        "--no-pretty",
        "--no-incremental",
        "--cache-dir",
        f"{sandbox.SCRATCH}/mypy",
        f"{TREE}/{TEST_FILE}",
    ]


def _pytest_command() -> list[str]:
    return [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "recorder",
        "-p",
        "no:cacheprovider",
        "--rootdir",
        TREE,
        "-c",
        f"{TREE}/pyproject.toml",
        f"{TREE}/{TEST_FILE}",
    ]


def _type_errors(seen: sandbox.Seen) -> str | None:
    """The test file's own type errors, or why mypy gave no answer on it; None if it has none.

    An error in another file the test imports is not the test's.
    """
    output = seen.output.decode("utf-8", "replace")
    own = [
        line
        for line in output.split("\n")
        if line.startswith(f"{TREE}/{TEST_FILE}:") and ": error:" in line
    ]
    if own:
        return "\n".join(own)
    if seen.timed_out or seen.hit_limit or seen.exit_status not in (0, 1):
        return f"mypy did not finish (exit {seen.exit_status})\n{output}"
    return None


def _classify(seen: sandbox.Seen) -> result.Run:
    observed: Any = result.Observed(
        seen.exit_status, seen.infra, seen.timed_out, seen.hit_limit, seen.lost
    )
    return result.classify(observed, seen.sent)
