#!/usr/bin/env python3
"""Test-quality check, part 2 (SPEC REQ-63, #392): types and a flake guard.

Over the Python test files a pull request adds, edits or renames:

1. `mypy` (the repo's pinned version and `[tool.mypy]` config) runs on those files. An error
   passes only if the base commit's baseline `tools/ci/test_quality_types_baseline.json` holds
   that diagnostic for the file (under its old path, for a rename) at that count or higher. The
   baseline is read at the merge base, so a change can't add to its own allowance; a head
   baseline may not gain an entry or a count, must match what mypy reports for each changed
   file (a fixed error leaves the baseline, a renamed file's entries move with it), and is
   validated.
2. Each test function the change adds or whose code it changes (also under `if`, `try`, `with` or
   `match`, in a `Test*` class or a `TestCase`; counting the module-level data its decorators
   name, in-place updates of it included, and the conditions it sits under)
   passes three runs in a row with `CI=true`, on the unmutated code: every selected case
   must report PASSED in every run, so a skip proves nothing. `--behaviour` runs the same guard
   over the changed `tests/behaviour/` tests, for the `ppe` job.

    python3 tools/ci/test_quality_types.py --base <sha> --head <sha> [--behaviour]
    python3 tools/ci/test_quality_types.py --write-baseline     # the rollout; refuses to overwrite
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE_REL = "tools/ci/test_quality_types_baseline.json"
RUNS = 3
MYPY_DIRS = ("node", "tests/node")
RUN_TIMEOUT = 240
COLLECT_TIMEOUT = 240
GIT_TIMEOUT = 60  # one blob read; the cleanup's commands have the same cap, outside the budget
BEHAVIOUR_RUN_TIMEOUT = 600  # the PPE's tests wait on CPU-only generation
# `-v` prints `<node id> <OUTCOME> [ NN%]` for every case: passes, skips, xfails and errors alike.
# The node id is greedy and the line anchored, so a result word inside a parameter id
# (`test_x[label PASSED extra]`) is part of the id, and the last word is the outcome.
OUTCOME_RE = re.compile(
    r"^(?P<node>\S.*) (?P<outcome>PASSED|FAILED|SKIPPED|XFAIL|XPASS|ERROR)"
    r"(?: \(.*\))?(?: +\[ *\d+%\])?$",
    re.MULTILINE,
)
# The path runs to the first `:<line>: error:`, so a file name may hold a colon.
ERROR_RE = re.compile(r"^(?P<path>.+?):\d+: error: (?P<message>.*)$")


_DEADLINE: float | None = None  # monotonic time by which every subprocess must be done (--budget)


class BudgetSpent(subprocess.TimeoutExpired):
    """The shared `--budget` ran out (an operation's own cap expiring is a plain TimeoutExpired)."""


def _limit(args: list[str], timeout: float | None) -> float | None:
    """The time an operation may take: its own cap, cut to what the shared budget has left."""
    if _DEADLINE is None:
        return timeout
    left = _DEADLINE - time.monotonic()
    if left <= 0:
        raise BudgetSpent(args, 0)
    return left if timeout is None else min(timeout, left)


def run(
    args: list[str],
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    timeout = _limit(args, timeout)
    try:
        return subprocess.run(
            args,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            cwd=cwd or ROOT,
            env=env,
            timeout=timeout,
        )
    except BudgetSpent:
        raise
    except subprocess.TimeoutExpired as exc:
        if _DEADLINE is not None and time.monotonic() >= _DEADLINE:
            raise BudgetSpent(args, exc.timeout) from None  # the shared budget ended it
        raise


def git(*args: str) -> str:
    r = run(["git", *args])
    if r.returncode:
        raise SystemExit(f"::error::git {args[0]} failed: {r.stderr}")
    return r.stdout


def is_test_file(path: str) -> bool:
    return path.startswith("tests/") and path.endswith(".py")


def is_collected_file(path: str) -> bool:
    """A file pytest collects tests from (its default `python_files`)."""
    name = path.rsplit("/", 1)[-1]
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


def in_suite(path: str) -> bool:
    """A path the suite collects from at the base: under `tests/` (the `testpaths`) and named as
    pytest names test files. A file moved in from elsewhere had no tests there, so all are new."""
    return is_test_file(path) and is_collected_file(path)


def git_blob(rev: str, path: str) -> bytes | None:
    """The file's bytes at a commit (undecoded: Python source declares its own encoding)."""
    cmd = ["git", "show", f"{rev}:{path}"]
    try:
        r = subprocess.run(
            cmd, capture_output=True, check=False, cwd=ROOT, timeout=_limit(cmd, GIT_TIMEOUT)
        )
    except BudgetSpent:
        raise
    except subprocess.TimeoutExpired as exc:
        if _DEADLINE is not None and time.monotonic() >= _DEADLINE:
            raise BudgetSpent(cmd, exc.timeout) from None
        raise
    return r.stdout if r.returncode == 0 else None


def _refuse_line_break(path: str) -> None:
    """A CR or LF in a name can't be told from the end of a mypy diagnostic line (and the
    captured output's newline translation would split it), and a `[` or `::` is read by pytest as
    a node-id selector when the file is named on its command line (exit 4, before any test runs),
    so such a test file fails the check, with this message (SPEC REQ-63: a filename restriction)."""
    if "\r" in path or "\n" in path:
        raise SystemExit(f"::error::a test file name with a line break can't be checked: {path!r}")
    if ("[" in path or "::" in path) and is_collected_file(path):
        raise SystemExit(
            f"::error::a test file name with `[` or `::` can't be checked (pytest reads it as a "
            f"selector): {path!r}"
        )


def changed_files(base: str, head: str) -> dict[str, str | None]:
    """New path -> old path (None for an added file), for each test file added, edited or
    renamed between base and head. NUL-delimited, so a name with a quote, a tab or non-ASCII
    characters comes through as it is."""
    fields = git("diff", "--name-status", "-z", "-M", "--no-color", f"{base}...{head}").split("\0")
    out: dict[str, str | None] = {}
    i = 0
    while i < len(fields) and fields[i]:
        status = fields[i][0]
        if status == "R":
            old, new = fields[i + 1], fields[i + 2]
            i += 3
            if is_test_file(new):
                _refuse_line_break(new)
                out[new] = old
            continue
        path = fields[i + 1]
        i += 2
        # `T`: a symlink replaced by a regular file (or the reverse) at one path; the new content
        # has no old test to compare with, so it is judged as an addition.
        if status in ("A", "M", "T") and is_test_file(path):
            _refuse_line_break(path)
            out[path] = path if status == "M" else None
    return out


def mypy_counts(paths: list[str]) -> Counter[tuple[str, str]]:
    """(path, message) -> count of mypy errors in exactly these files. One mypy run per
    directory, with that directory on MYPYPATH, so a test's call into a typed sibling helper is
    checked against its real signature (as pytest imports it)."""
    counts: Counter[tuple[str, str]] = Counter()
    by_dir: dict[str, list[str]] = {}
    for path in paths:
        by_dir.setdefault(path.rsplit("/", 1)[0] if "/" in path else ".", []).append(path)
    for directory, group in sorted(by_dir.items()):
        counts += _mypy_group(group, directory)
    return counts


def _mypy_group(paths: list[str], directory: str) -> Counter[tuple[str, str]]:
    dirs = [
        str(ROOT / d) for d in (directory, *MYPY_DIRS)
    ]  # pytest puts the file's own directory first
    r = run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--explicit-package-bases",
            "--no-error-summary",
            "--no-pretty",
            "--hide-error-context",
            "--hide-column-numbers",
            "--hide-error-end",
            "--no-incremental",
            *paths,
        ],
        # The production package, the typed test helpers (`harness`, `fakefs`) and the file's own
        # directory, so a test's call into any of them is checked against its real signature.
        env={**os.environ, "MYPYPATH": os.pathsep.join(dirs)},
    )
    if r.returncode not in (0, 1):
        raise SystemExit(f"::error::mypy failed to run: {r.stdout}{r.stderr}")
    wanted = set(paths)
    counts: Counter[tuple[str, str]] = Counter()
    unread: list[str] = []
    parsed = 0
    # Only "\n" ends a diagnostic: `splitlines` also breaks at U+2028 and friends, which a file
    # name may hold.
    for line in r.stdout.split("\n"):
        own = _own_diagnostic(line, wanted)
        if own is not None:
            parsed += 1
            counts[own] += 1
            continue
        m = ERROR_RE.match(line)
        if not m:
            if ": error:" in line:
                unread.append(line)
            continue
        parsed += 1  # an error in a file this check doesn't judge (an imported module)
    if unread or (r.returncode == 1 and not parsed):
        shown_out = "\n".join(unread) or r.stdout
        raise SystemExit(f"::error::mypy reported errors this check could not read: {shown_out}")
    return counts


def _own_diagnostic(line: str, wanted: set[str]) -> tuple[str, str] | None:
    """(path, message) if the line is a diagnostic for one of the checked files: matched against
    the file names themselves, so a name holding `:3: error:` is not cut short."""
    for path in sorted(wanted, key=len, reverse=True):
        native = path.replace("/", os.sep)  # mypy prints the platform's separator
        for shown in (native, str(ROOT / native)):
            if line.startswith(shown + ":"):
                m = re.match(r"(\d+): error: (.*)$", line[len(shown) + 1 :])
                if m:
                    return path, m[2]
    return None


Diagnostics = Counter[tuple[str, str]]


def encode(counts: Diagnostics) -> dict[str, object]:
    """The baseline's JSON form: each distinct message once, and per file its messages by index
    (the same message recurs across files, so the file stays small enough to review)."""
    messages = sorted({m for (_, m) in counts})
    index = {m: str(i) for i, m in enumerate(messages)}
    files: dict[str, dict[str, int]] = {}
    for (path, message), n in sorted(counts.items()):
        files.setdefault(path, {})[index[message]] = n
    return {"messages": messages, "files": files}


def decode(data: object, label: str) -> Diagnostics:
    """A baseline's counts, or a stop with a clear error if it is malformed: an object holding
    a `messages` list of strings and `files`, paths each mapping message indexes to positive
    integer counts."""
    if not isinstance(data, dict) or set(data) != {"messages", "files"}:
        raise SystemExit(f"::error::{label} baseline is not an object of messages and files")
    messages, files = data["messages"], data["files"]
    if not isinstance(messages, list) or not all(isinstance(m, str) for m in messages):
        raise SystemExit(f"::error::{label} baseline messages are not a list of strings")
    if not isinstance(files, dict):
        raise SystemExit(f"::error::{label} baseline files are not an object")
    out: Diagnostics = Counter()
    for path, entries in files.items():
        if not isinstance(entries, dict):
            raise SystemExit(f"::error::{label} baseline entry for {path!r} is not an object")
        for i, n in entries.items():
            if not (i.isdecimal() and int(i) < len(messages)):
                raise SystemExit(f"::error::{label} baseline index {i!r} for {path!r} is unknown")
            if not isinstance(n, int) or isinstance(n, bool) or n < 1:
                raise SystemExit(
                    f"::error::{label} baseline count for {path!r}: {i!r} is not a positive integer"
                )
            out[(path, messages[int(i)])] = n
    return out


def baseline_at(rev: str, label: str) -> Diagnostics | None:
    """The baseline at a commit; None if that commit has none (the rollout)."""
    blob = git_blob(rev, BASELINE_REL)
    if blob is None:
        return None
    try:
        data = json.loads(blob)
    except ValueError:
        raise SystemExit(f"::error::{label} baseline is not valid JSON") from None
    return decode(data, label)


def type_failures(
    changed: dict[str, str | None], found: Diagnostics, base: Diagnostics
) -> list[str]:
    """Each diagnostic in a changed file needs a base-baseline entry for that same message,
    under the old path of a renamed file (none for an added file), at that count or higher."""
    failures: list[str] = []
    for (path, message), n in sorted(found.items()):
        old = changed[path]
        over = n - (base[(old, message)] if old else 0)
        if over > 0:
            failures.append(
                f"::error file={path}::mypy: {over} more than the baseline of: {message}"
            )
    return failures


def baseline_growth(
    head: Diagnostics, base: Diagnostics | None, renames: dict[str, str | None]
) -> list[str]:
    """Head baseline entries that exceed the base's for the same diagnostic (a renamed file's
    entries are measured against its old path); nothing when the base has none (the rollout)."""
    if base is None:
        return []
    failures = []
    for (path, message), n in sorted(head.items()):
        allowed = base[(renames.get(path) or path, message)]
        if n > allowed:
            failures.append(f"::error::baseline entry grew: {path}: {message} ({allowed} -> {n})")
    return failures


def stale_baseline(
    changed: dict[str, str | None], found: Diagnostics, head: Diagnostics
) -> list[str]:
    """For each changed file, the head baseline must hold exactly what mypy reports now: a fixed
    error leaves the baseline (or it would pass again if the error came back), and a renamed
    file's entries move to the new path."""
    failures = []
    for path, old in sorted(changed.items()):
        have = Counter({k: n for k, n in head.items() if k[0] == path})
        want = Counter({k: n for k, n in found.items() if k[0] == path})
        if have != want:
            failures.append(
                f"::error file={path}::baseline out of date: update its entries in {BASELINE_REL} "
                f"to what mypy reports now ({sum(want.values())}, not {sum(have.values())})"
            )
        if old and old != path and any(k[0] == old for k in head):
            failures.append(
                f"::error file={old}::baseline still has entries for the renamed path {old}; "
                f"move them to {path}"
            )
    return failures


def _is_testcase(node: ast.ClassDef) -> bool:
    """A class unittest's `TestCase` family: pytest collects it whatever its name."""
    for base in node.bases:
        name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
        if name.endswith("TestCase"):
            return True
    return False


def _has_init(node: ast.ClassDef) -> bool:
    return any(isinstance(n, ast.FunctionDef) and n.name == "__init__" for n in node.body)


def test_sources(source: bytes) -> dict[str, str]:
    """Qualified name -> a line-number-free dump, for each test function in a module, as pytest
    collects them: also inside an `if`, `try`, `with` or `match`, in a `Test*` class without an
    `__init__` or in any `TestCase` subclass. A name defined in several branches joins their
    dumps. The dump also holds the module-level data a decorator names (a parametrize table, with
    its in-place updates) and the conditions the test sits under, so a change to a case's input
    or to a guard that adds the test selects it. Limit: a module-level `pytest.skip(...,
    allow_module_level=True)` under an `if` is not followed. `source` is bytes, so Python's own
    rules for a BOM and a coding declaration apply."""
    out: dict[str, str] = {}
    data: dict[str, list[ast.AST]] = {}  # name -> the values assigned to it
    tree = ast.parse(source)

    def root(node: ast.AST) -> str | None:
        """The name at the base of `NAME`, `NAME.attr` or `NAME[key]`."""
        while isinstance(node, ast.Attribute | ast.Subscript):
            node = node.value
        return node.id if isinstance(node, ast.Name) else None

    def record(name: str | None, value: ast.AST) -> None:
        if name:
            data.setdefault(name, []).append(value)

    def collect(body: list[ast.stmt], loop: ast.stmt | None = None) -> None:
        """Module-level statements only (not a function's or class's own): what each name holds.
        Inside a `for` or `while`, the whole loop is the value, so what it iterates counts."""
        for node in body:
            whole = loop or node
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    for name in ast.walk(target):
                        if isinstance(name, ast.Name):
                            record(name.id, loop or node.value)
            elif isinstance(node, ast.AnnAssign | ast.AugAssign) and node.value:
                record(root(node.target), whole if loop else node.value)
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    record(root(target), whole)
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                # `CASES.append(2)`, `T['k'].extend(...)`: an in-place update; `fill(CASES)`: a
                # helper that may update what it is given (it and its body are the value).
                call = node.value
                if isinstance(call.func, ast.Attribute):
                    record(root(call.func.value), whole if loop else call)
                for arg in [*call.args, *(k.value for k in call.keywords)]:
                    record(root(arg), whole if loop else call)
                if isinstance(call.func, ast.Name):
                    calls.append(call)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                if not node.name.startswith("test") and not node.name.startswith("Test"):
                    record(node.name, node)  # a helper a table's value or update may call
            elif isinstance(node, ast.For | ast.AsyncFor | ast.While):
                collect(node.body + node.orelse, loop or node)
            elif isinstance(node, ast.If):
                collect(node.body + node.orelse, loop)
            elif isinstance(node, ast.Try | ast.TryStar):
                collect(node.body + node.orelse + node.finalbody, loop)
                for handler in node.handlers:
                    collect(handler.body, loop)
            elif isinstance(node, ast.With | ast.AsyncWith):
                collect(node.body, loop)

    calls: list[ast.Call] = []
    collect(tree.body)
    for call in calls:  # a helper that reads or changes a module name with no argument for it
        fn = getattr(call.func, "id", "")
        for helper in list(data.get(fn, [])):
            for used in ast.walk(helper):
                if isinstance(used, ast.Name) and used.id in data and used.id != fn:
                    data[used.id].append(call)

    def inputs(decos: list[ast.AST]) -> str:
        """The data the decorators (the test's, its classes'), the conditions it sits under and
        `pytestmark` name."""
        seen: set[str] = set()
        todo = ["pytestmark"] + [
            n.id for deco in decos for n in ast.walk(deco) if isinstance(n, ast.Name)
        ]
        dump = ""
        while todo:
            name = todo.pop()
            if name in seen or name not in data:
                continue
            seen.add(name)
            for value in data[name]:
                dump += f"|{name}={ast.dump(value)}"
                todo += [n.id for n in ast.walk(value) if isinstance(n, ast.Name)]
        return dump

    def walk(body: list[ast.stmt], prefix: str, outer: list[ast.AST] | None = None) -> None:
        outer = outer or []
        for node in body:
            if isinstance(node, ast.ClassDef):
                if _is_testcase(node) or (node.name.startswith("Test") and not _has_init(node)):
                    # The class's own data (a table in its body) is part of each of its methods.
                    local = [
                        n
                        for n in node.body
                        if not isinstance(n, ast.ClassDef)
                        and not (
                            isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
                            and n.name.startswith("test")
                        )
                    ]
                    walk(
                        node.body, f"{prefix}{node.name}::", [*outer, *node.decorator_list, *local]
                    )
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    key = f"{prefix}{node.name}"
                    out[key] = (
                        out.get(key, "")
                        + ast.dump(node)
                        + "".join(ast.dump(d) for d in outer)
                        + inputs([*outer, *node.decorator_list])
                    )
            elif isinstance(node, ast.If):
                # The condition is part of each test below it: flipping it adds or drops a test.
                walk(node.body, prefix, [*outer, node.test])
                walk(node.orelse, prefix, [*outer, node.test])
            elif isinstance(node, ast.Try | ast.TryStar):
                walk(node.body, prefix, outer)
                # What a handler catches, and the body it guards, decide whether it runs.
                guard = [*outer, *node.body]
                for handler in node.handlers:
                    walk(handler.body, prefix, [*guard, *([handler.type] if handler.type else [])])
                walk(node.orelse, prefix, guard)
                walk(node.finalbody, prefix, outer)
            elif isinstance(node, ast.With | ast.AsyncWith):
                walk(node.body, prefix, [*outer, *node.items])
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    walk(
                        case.body,
                        prefix,
                        [*outer, node.subject, case.pattern, *([case.guard] if case.guard else [])],
                    )

    walk(tree.body, "")
    return out


def changed_tests(
    changed: dict[str, str | None], base: str, head: str, behaviour: bool = False
) -> tuple[list[str], list[str]]:
    """(pytest node ids of the tests the change adds or whose code it changes, failures). The
    `tests/behaviour/` files are the PPE's: selected only with `behaviour`."""
    ids: list[str] = []
    failures: list[str] = []
    for path, old in sorted(changed.items()):
        if path.startswith("tests/behaviour/") != behaviour or not is_collected_file(path):
            continue
        new_blob = git_blob(head, path)
        if new_blob is None:
            failures.append(f"::error file={path}::not readable at {head}")
            continue
        try:
            new_tests = test_sources(new_blob)
        except (SyntaxError, ValueError) as exc:
            failures.append(f"::error file={path}::cannot parse the test file: {exc}")
            continue
        old_tests: dict[str, str] = {}
        # An old path pytest wouldn't have collected from has no tests: all of the new are new.
        old_blob = git_blob(base, old) if old and in_suite(old) else None
        if old_blob is not None:
            try:
                old_tests = test_sources(old_blob)
            except (SyntaxError, ValueError):
                old_tests = {}  # the old file didn't parse: every test counts as new
        for name, dump in new_tests.items():
            if old_tests.get(name) != dump:
                ids.append(f"{path}::{name}")
    return ids, failures


def case_lines(stdout: str) -> list[str]:
    """The node ids in `--collect-only -q` output. Only "\\n" ends one: `splitlines` also breaks at
    U+2028 and friends, which a checkout path may hold."""
    return [ln for ln in stdout.split("\n") if "::" in ln and not ln.startswith(" ")]


def test_id(case: str) -> str:
    """The test a case belongs to (a parametrised test is one id and several cases)."""
    file, _, rest = case.partition("::")
    return f"{file}::{rest.split('[', 1)[0]}"


class CollectionFailed(Exception):
    """pytest could not collect the selected tests."""


def collected(ids: list[str], behaviour: bool, env: dict[str, str]) -> tuple[list[str], list[str]]:
    """(the cases pytest collects for these ids under the marker expression, ids it collects
    no case for). A parametrised test is one id and several cases."""
    r = run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + ["-m", "behaviour" if behaviour else "not behaviour", *ids],
        env=env,
        timeout=COLLECT_TIMEOUT,
    )
    if r.returncode:  # a failed collection can print the ids and still be no reference set
        raise CollectionFailed(
            f"::error::flake guard: collecting the tests failed (pytest exit {r.returncode}):\n"
            f"{r.stdout[-2000:]}{r.stderr[-1000:]}"
        )
    cases = case_lines(r.stdout)
    absent = [i for i in ids if not any(c == i or c.startswith(f"{i}[") for c in cases)]
    return cases, absent


def outcomes(output: str) -> dict[str, str]:
    """Case -> outcome, from pytest's `-v` lines."""
    return {m["node"]: m["outcome"] for m in OUTCOME_RE.finditer(output)}


def unpassed(cases: list[str], output: str) -> list[str]:
    """The collected cases that did not pass in this run (a skip proves nothing, and a case
    the run did not report is missing)."""
    seen = outcomes(output)
    return [c for c in cases if seen.get(c) != "PASSED"]


def extra_cases(cases: list[str], output: str) -> list[str]:
    """Cases the run reported that the first collection did not hold: a repeat with new cases
    is not the same test passing again."""
    return [c for c in outcomes(output) if c not in cases]


def collect_files(
    files: list[str], behaviour: bool, cwd: Path | None = None, any_marker: bool = False
) -> tuple[list[str], str | None]:
    """(the cases pytest collects from these files under the marker expression, an error line if
    it could not). `cwd` is the tree to collect in: the base worktree, for the old files."""
    if not files:
        return [], None
    marker = "" if any_marker else "behaviour" if behaviour else "not behaviour"
    try:
        r = run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
            + ["-m", marker, *files],
            env={**os.environ, "CI": "true"},
            timeout=COLLECT_TIMEOUT,
            cwd=cwd,
        )
    except BudgetSpent:
        raise
    except subprocess.TimeoutExpired:
        return [], f"::error::collecting the changed test files hung for {COLLECT_TIMEOUT} s"
    if r.returncode not in (0, 5):
        return [], (
            f"::error::collecting the changed test files failed:\n"
            f"{r.stdout[-2000:]}{r.stderr[-1000:]}"
        )
    return case_lines(r.stdout), None


def in_mode(changed: dict[str, str | None], behaviour: bool) -> list[str]:
    return [
        p
        for p in sorted(changed)
        if (p.startswith("tests/behaviour/") == behaviour) and is_collected_file(p)
    ]


def new_cases(
    changed: dict[str, str | None], base: str, behaviour: bool, head_cases: list[str]
) -> list[str]:
    """The test ids of cases pytest collects at the head and did not collect at the base, from
    the same file (under its old path for a rename): what a changed guard, a table in a
    class or an in-place update adds, whatever source form made it. A base that can't be
    collected counts every head case as new."""
    old_of = {p: o for p, o in changed.items() if o and p in in_mode(changed, behaviour)}
    olds = sorted(o for o in old_of.values() if in_suite(o))
    before: set[str] = set()
    if olds:
        tmp = Path(tempfile.mkdtemp(prefix="tq-base-"))
        try:
            added = run(["git", "worktree", "add", "--detach", "-q", str(tmp), base])
            if added.returncode == 0:
                cases, err = collect_files(olds, behaviour, tmp)
                if err is None:
                    to_new = {o: p for p, o in old_of.items()}
                    for c in cases:
                        file, _, rest = c.partition("::")
                        before.add(f"{to_new[file]}::{rest}")
        finally:  # outside the budget (each command capped): a spent budget must not leave it
            for cmd in (["worktree", "remove", "--force", str(tmp)], ["worktree", "prune"]):
                try:
                    subprocess.run(
                        ["git", *cmd],
                        cwd=ROOT,
                        capture_output=True,
                        check=False,
                        timeout=GIT_TIMEOUT,
                    )
                except subprocess.TimeoutExpired:
                    pass  # the next command and the directory removal still run
            shutil.rmtree(tmp, ignore_errors=True)
    return sorted({test_id(c) for c in head_cases if c not in before})


def undiscovered(
    changed: dict[str, str | None],
    behaviour: bool,
    ids: list[str],
    cases: list[str] | None = None,
) -> list[str]:
    """Tests pytest collects from the changed files that source discovery does not know: a
    form this scanner does not follow must be reported, not left out of the three runs."""
    files = in_mode(changed, behaviour)
    if not files:
        return []
    if cases is None:
        cases, err = collect_files(files, behaviour)
        if err:
            return [err]
    known: set[str] = set()
    for path in files:
        known |= {f"{path}::{name}" for name in test_sources((ROOT / path).read_bytes())}
    found = {test_id(c) for c in cases}
    return [
        f"::error file={n.split('::', 1)[0]}::pytest collects {n} but test discovery does not "
        f"know it: extend test_sources in {Path(__file__).name}"
        for n in sorted(found - known)
    ]


def flake_failures(
    ids: list[str], behaviour: bool = False, expected: list[str] | None = None
) -> list[str]:
    """Three runs of the selected tests. Under `behaviour` (the PPE), run 1 is the whole
    selection together and runs 2 and 3 run each test alone: a test that needs another to run
    first fails there (SPEC REQ-63)."""
    if not ids:
        return []
    env = {**os.environ, "CI": "true"}
    limit = BEHAVIOUR_RUN_TIMEOUT if behaviour else RUN_TIMEOUT
    marker = "behaviour" if behaviour else "not behaviour"
    try:
        cases, absent = collected(ids, behaviour, env)
    except BudgetSpent:
        raise
    except subprocess.TimeoutExpired:
        return [f"::error::flake guard: collecting the tests hung for {COLLECT_TIMEOUT} s"]
    except CollectionFailed as exc:
        return [str(exc)]
    if absent:
        return [f"::error::flake guard: no case is collected for {', '.join(absent)}"]
    lost = [c for c in expected or [] if test_id(c) in ids and c not in cases]
    if lost:  # a case the first collection saw and this one does not: nothing stable to repeat
        return [
            f"::error::flake guard: the collection lost cases it held before: {', '.join(lost)}"
        ]
    for n in range(1, RUNS + 1):
        alone = behaviour and n > 1
        for unit in [[i] for i in ids] if alone else [ids]:
            mine = [c for c in cases if test_id(c) in unit]
            try:
                r = run(
                    [sys.executable, "-m", "pytest", "-m", marker]
                    + ["-p", "no:cacheprovider", "-v", *unit],
                    env=env,
                    timeout=limit,
                )
            except BudgetSpent:
                raise
            except subprocess.TimeoutExpired:
                return [f"::error::flake guard: run {n} of {RUNS} hung or ran out of time"]
            how = f"on its own ({unit[0]})" if alone else "on the unmutated code"
            tail = f"{r.stdout[-3000:]}{r.stderr[-1000:]}"
            if r.returncode:
                return [f"::error::flake guard: run {n} of {RUNS} failed {how}\n{tail}"]
            missing = unpassed(mine, r.stdout)  # -v: every case, whatever its outcome
            extra = extra_cases(mine, r.stdout)
            if missing or extra:
                return [
                    f"::error::flake guard: run {n} of {RUNS} is not the collected cases passing "
                    f"(no pass for: {', '.join(missing) or 'none'}; cases the collection did not "
                    f"hold: {', '.join(extra) or 'none'})\n{tail}"
                ]
    return []


def write_baseline() -> int:
    baseline = ROOT / BASELINE_REL
    if baseline.exists():
        print("::error::the baseline exists; it may shrink by hand, never be rewritten")
        return 1
    paths = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("*.py"))
    baseline.parent.mkdir(parents=True, exist_ok=True)
    baseline.write_text(json.dumps(encode(mypy_counts(paths)), indent=0, sort_keys=True) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    global _DEADLINE
    try:
        return _main(argv)
    except BudgetSpent:
        print("::error::test-quality part 2 ran out of its --budget")
        return 1
    except subprocess.TimeoutExpired as exc:
        print(f"::error::test-quality part 2: an operation hit its own time cap: {exc.cmd}")
        return 1
    finally:
        _DEADLINE = None  # the budget is this call's own


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument(
        "--behaviour", action="store_true", help="only the flake guard, over tests/behaviour"
    )
    ap.add_argument(
        "--budget", type=float, help="seconds for every subprocess together; the check fails after"
    )
    args = ap.parse_args(argv)
    if args.write_baseline:
        return write_baseline()
    if not (args.base and args.head):
        ap.error("--base and --head are required")
    if args.budget:
        global _DEADLINE
        _DEADLINE = time.monotonic() + args.budget
    head_sha = git("rev-parse", "--verify", f"{args.head}^{{commit}}").strip()
    if (
        head_sha != git("rev-parse", "HEAD").strip()
        or git("status", "--porcelain", "--untracked-files=no").strip()
    ):
        # Discovery reads --head's blobs; mypy and pytest read the working tree: they must agree.
        raise SystemExit(f"::error::--head {args.head} is not the checked-out, unmodified tree")
    base_sha = git("merge-base", args.base, args.head).strip()
    changed = changed_files(base_sha, args.head)
    ids, failures = changed_tests(changed, base_sha, args.head, args.behaviour)
    if failures:  # a file that doesn't parse: mypy would stop on it, with a worse message
        for f in failures:
            print(f)
        return 1
    if not args.behaviour:
        base = baseline_at(base_sha, "base")
        head_baseline = baseline_at(args.head, "head")
        if base is not None and head_baseline is None:
            failures.append(f"::error::{BASELINE_REL} is deleted; it may shrink, never go away")
        found = mypy_counts(sorted(changed))
        failures += type_failures(changed, found, base or Counter())
        renames: dict[str, str | None] = {p: o for p, o in changed.items() if o}
        failures += baseline_growth(head_baseline or Counter(), base, renames)
        failures += stale_baseline(changed, found, head_baseline or Counter())
    expected: list[str] = []
    cases, err = collect_files(in_mode(changed, args.behaviour), args.behaviour)
    if err:
        failures.append(err)
    else:
        # What pytest collects, not only what the source diff shows: a guard, table or update
        # that adds a case selects its test; a test the source names but pytest doesn't collect
        # (a class it skips) is not run.
        grown = new_cases(changed, base_sha, args.behaviour, cases)
        seen = {test_id(c) for c in cases}
        # A module-level test the source names and pytest does not collect (a marker, say) was
        # not run: that fails. In a class, the scanner only approximates pytest's rules, so pytest
        # decides and the test is left out.
        every, every_err = collect_files(
            in_mode(changed, args.behaviour), args.behaviour, any_marker=True
        )
        if every_err:  # no answer is not "pytest skips it": a hung or failed collection fails
            failures.append(every_err)
        unfiltered = {test_id(c) for c in every}
        failures += [
            f"::error::flake guard: no case is collected for {i}"
            for i in ids
            if i not in seen and (i.count("::") == 1 or i in unfiltered)
        ]
        ids = sorted({*ids, *grown} & seen)
        expected = [c for c in cases if test_id(c) in ids]
        failures += undiscovered(changed, args.behaviour, ids, cases)
    failures += flake_failures(ids, args.behaviour, expected)
    for f in failures:
        print(f)
    print(
        f"test-quality part 2: {len(changed)} changed test file(s), {len(ids)} selected test(s), "
        f"{len(failures)} failure(s)"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
