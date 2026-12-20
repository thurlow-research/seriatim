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
2. Each test function the change adds or whose code it changes (in a module-level `if`, `try`
   or `with` too) passes three runs in a row with `CI=true`, on the unmutated code: every
   selected case must report PASSED in every run, so a skip proves nothing. `--behaviour` runs
   the same guard over the changed `tests/behaviour/` tests, for the `ppe` job.

    python3 tools/ci/test_quality_types.py --base <sha> --head <sha> [--behaviour]
    python3 tools/ci/test_quality_types.py --write-baseline     # the rollout; refuses to overwrite
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE_REL = "tools/ci/test_quality_types_baseline.json"
RUNS = 3
RUN_TIMEOUT = 240
BEHAVIOUR_RUN_TIMEOUT = 600  # the PPE's tests wait on CPU-only generation
PASSED_RE = re.compile(r"^PASSED (?P<node>\S.*)$", re.MULTILINE)
ERROR_RE = re.compile(r"^(?P<path>[^:\n]+):\d+: error: (?P<message>.*)$")


def run(
    args: list[str], env: dict[str, str] | None = None, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        cwd=ROOT,
        env=env,
        timeout=timeout,
    )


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


def git_blob(rev: str, path: str) -> bytes | None:
    """The file's bytes at a commit (undecoded: Python source declares its own encoding)."""
    r = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, check=False, cwd=ROOT)
    return r.stdout if r.returncode == 0 else None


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
                out[new] = old
            continue
        path = fields[i + 1]
        i += 2
        if status in "AM" and is_test_file(path):
            out[path] = path if status == "M" else None
    return out


def mypy_counts(paths: list[str]) -> Counter[tuple[str, str]]:
    """(path, message) -> count of mypy errors in exactly these files."""
    if not paths:
        return Counter()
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
        ]
    )
    if r.returncode not in (0, 1):
        raise SystemExit(f"::error::mypy failed to run: {r.stdout}{r.stderr}")
    wanted = set(paths)
    counts: Counter[tuple[str, str]] = Counter()
    parsed = 0
    for line in r.stdout.splitlines():
        m = ERROR_RE.match(line)
        if m:
            parsed += 1
            shown = Path(m["path"])
            if shown.is_absolute() and shown.is_relative_to(ROOT):
                shown = shown.relative_to(ROOT)
            path = shown.as_posix() if os.sep == "\\" else str(shown)
            if path in wanted:
                counts[(path, m["message"])] += 1
    if r.returncode == 1 and not parsed:
        raise SystemExit(f"::error::mypy reported errors this check could not read: {r.stdout}")
    return counts


Diagnostics = Counter[tuple[str, str]]


def encode(counts: Diagnostics) -> dict[str, int]:
    return {json.dumps([p, m]): n for (p, m), n in sorted(counts.items())}


def decode(data: object, label: str) -> Diagnostics:
    """A baseline's counts, or a stop with a clear error if it is malformed: a JSON object of
    `[path, message]` keys with positive integer counts."""
    if not isinstance(data, dict):
        raise SystemExit(f"::error::{label} baseline is not a JSON object")
    out: Diagnostics = Counter()
    for k, n in data.items():
        try:
            key = json.loads(k)
        except ValueError:
            key = None
        if not (isinstance(key, list) and len(key) == 2 and all(isinstance(x, str) for x in key)):
            raise SystemExit(
                f"::error::{label} baseline has a key that is not [path, message]: {k!r}"
            )
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise SystemExit(f"::error::{label} baseline count for {k!r} is not a positive integer")
        out[(key[0], key[1])] = n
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


def test_sources(source: bytes) -> dict[str, str]:
    """Qualified name -> a line-number-free dump, for each test function in a module, as pytest
    collects them: also inside a module-level or class-level `if`, `try` or `with`. A name
    defined in several branches joins their dumps. `source` is bytes, so Python's own rules for
    a BOM and a coding declaration apply."""
    out: dict[str, str] = {}

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                if node.name.startswith("Test"):
                    walk(node.body, f"{prefix}{node.name}::")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    key = f"{prefix}{node.name}"
                    out[key] = out.get(key, "") + ast.dump(node)
            elif isinstance(node, ast.If):
                walk(node.body, prefix)
                walk(node.orelse, prefix)
            elif isinstance(node, ast.Try | ast.TryStar):
                walk(node.body, prefix)
                for handler in node.handlers:
                    walk(handler.body, prefix)
                walk(node.orelse, prefix)
                walk(node.finalbody, prefix)
            elif isinstance(node, ast.With | ast.AsyncWith):
                walk(node.body, prefix)

    walk(ast.parse(source).body, "")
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
        old_blob = git_blob(base, old) if old else None
        if old_blob is not None:
            try:
                old_tests = test_sources(old_blob)
            except (SyntaxError, ValueError):
                old_tests = {}  # the old file didn't parse: every test counts as new
        for name, dump in new_tests.items():
            if old_tests.get(name) != dump:
                ids.append(f"{path}::{name}")
    return ids, failures


def collected(ids: list[str], behaviour: bool, env: dict[str, str]) -> tuple[list[str], list[str]]:
    """(the cases pytest collects for these ids under the marker expression, ids it collects
    no case for). A parametrised test is one id and several cases."""
    r = run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        + ["-m", "behaviour" if behaviour else "not behaviour", *ids],
        env=env,
        timeout=RUN_TIMEOUT,
    )
    cases = [ln for ln in r.stdout.splitlines() if "::" in ln and not ln.startswith(" ")]
    absent = [i for i in ids if not any(c == i or c.startswith(f"{i}[") for c in cases)]
    return cases, absent


def unpassed(cases: list[str], output: str) -> list[str]:
    """The cases with no PASSED line in pytest's `-rA` report (a skip proves nothing)."""
    passed = {m["node"] for m in PASSED_RE.finditer(output)}
    return [c for c in cases if c not in passed]


def flake_failures(ids: list[str], behaviour: bool = False) -> list[str]:
    if not ids:
        return []
    env = {**os.environ, "CI": "true"}
    limit = BEHAVIOUR_RUN_TIMEOUT if behaviour else RUN_TIMEOUT
    try:
        cases, absent = collected(ids, behaviour, env)
    except subprocess.TimeoutExpired:
        return [f"::error::flake guard: collecting the tests hung for {RUN_TIMEOUT} s"]
    if absent:
        return [f"::error::flake guard: no case is collected for {', '.join(absent)}"]
    for n in range(1, RUNS + 1):
        try:
            r = run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-m",
                    "behaviour" if behaviour else "not behaviour",
                ]
                + ["-p", "no:cacheprovider", "-q", "-rA", *ids],
                env=env,
                timeout=limit,
            )
        except subprocess.TimeoutExpired:
            return [f"::error::flake guard: run {n} of {RUNS} hung for {limit} s"]
        tail = f"{r.stdout[-3000:]}{r.stderr[-1000:]}"
        if r.returncode:
            return [f"::error::flake guard: run {n} of {RUNS} failed on the unmutated code\n{tail}"]
        missing = unpassed(cases, r.stdout)
        if missing:
            return [
                f"::error::flake guard: run {n} of {RUNS} has no passing result for "
                f"{', '.join(missing)} (skipped, deselected or not run)\n{tail}"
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument(
        "--behaviour", action="store_true", help="only the flake guard, over tests/behaviour"
    )
    args = ap.parse_args(argv)
    if args.write_baseline:
        return write_baseline()
    if not (args.base and args.head):
        ap.error("--base and --head are required")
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
    failures += flake_failures(ids, args.behaviour)
    for f in failures:
        print(f)
    print(
        f"test-quality part 2: {len(changed)} changed test file(s), {len(ids)} selected test(s), "
        f"{len(failures)} failure(s)"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
