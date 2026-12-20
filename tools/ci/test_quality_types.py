#!/usr/bin/env python3
"""Test-quality check, part 2 (SPEC REQ-63, #392): types and a flake guard.

Over the Python test files a pull request adds, edits or renames:

1. `mypy` (the repo's pinned version and `[tool.mypy]` config) runs on those files. An error
   passes only if the base commit's baseline `tools/ci/test_quality_types_baseline.json` holds
   it at that count or higher. The baseline is read at the merge base, so a change can't add to
   its own allowance, and a head baseline that gains an entry or a count fails.
2. Each test function the change adds or whose code it changes passes three runs in a row with
   `CI=true`, on the unmutated code.

    python3 tools/ci/test_quality_types.py --base <sha> --head <sha>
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
RUN_TIMEOUT = 240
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


def changed_files(base: str, head: str) -> dict[str, str | None]:
    """New path -> old path (None for an added file), for each test file added, edited or
    renamed between base and head."""
    out: dict[str, str | None] = {}
    for line in git("diff", "--name-status", "-M", "--no-color", f"{base}...{head}").splitlines():
        fields = line.split("\t")
        status = fields[0]
        if status[0] in "AM" and is_test_file(fields[1]):
            out[fields[1]] = fields[1] if status[0] == "M" else None
        elif status[0] == "R" and is_test_file(fields[2]):
            out[fields[2]] = fields[1]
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
            if m["path"].replace("\\", "/") in wanted:
                counts[(m["path"].replace("\\", "/"), m["message"])] += 1
    if r.returncode == 1 and not parsed:
        raise SystemExit(f"::error::mypy reported errors this check could not read: {r.stdout}")
    return counts


def encode(counts: Counter[tuple[str, str]]) -> dict[str, int]:
    return {f"{p}\t{m}": n for (p, m), n in sorted(counts.items())}


def decode(data: dict[str, int]) -> Counter[tuple[str, str]]:
    out: Counter[tuple[str, str]] = Counter()
    for k, n in data.items():
        path, _, message = k.partition("\t")
        out[(path, message)] = n
    return out


def baseline_at(rev: str) -> dict[str, int] | None:
    """The baseline at a commit; None if that commit has none (the rollout)."""
    r = run(["git", "show", f"{rev}:{BASELINE_REL}"])
    return json.loads(r.stdout) if r.returncode == 0 else None


def per_file(counts: Counter[tuple[str, str]]) -> Counter[str]:
    total: Counter[str] = Counter()
    for (path, _), n in counts.items():
        total[path] += n
    return total


def type_failures(
    changed: dict[str, str | None], found: Counter[tuple[str, str]], base: dict[str, int]
) -> list[str]:
    """A changed file may have no more errors than the base baseline holds for it (under the
    old path of a renamed file; none for an added file). The total, not each message, so a mypy
    or source change that rewords an inherited error doesn't turn it into a new one."""
    allowed = per_file(decode(base))
    failures: list[str] = []
    for path, n in sorted(per_file(found).items()):
        old = changed[path]
        over = n - (allowed.get(old, 0) if old else 0)
        if over > 0:
            first = next(m for (p, m) in sorted(found) if p == path)
            failures.append(
                f"::error file={path}::mypy: {over} more error(s) than the baseline; first: {first}"
            )
    return failures


def baseline_growth(head: dict[str, int], base: dict[str, int] | None) -> list[str]:
    """Files whose total in a head baseline exceeds the base's total for that file; none when
    the base has none (the rollout). Entries may be re-worded or moved, never grow in total."""
    if base is None:
        return []
    allowed = per_file(decode(base))
    return [
        f"::error::baseline entry grew: {path} ({allowed.get(path, 0)} -> {n})"
        for path, n in sorted(per_file(decode(head)).items())
        if n > allowed.get(path, 0)
    ]


def test_sources(source: str) -> dict[str, str]:
    """Qualified name -> a line-number-free dump, for each test function in a module."""
    out: dict[str, str] = {}

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                if node.name.startswith("Test"):
                    walk(node.body, f"{prefix}{node.name}::")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
                "test"
            ):
                out[f"{prefix}{node.name}"] = ast.dump(node)

    walk(ast.parse(source).body, "")
    return out


def changed_tests(changed: dict[str, str | None], base: str, head: str) -> list[str]:
    """pytest node ids of the tests the change adds or whose code it changes."""
    ids: list[str] = []
    for path, old in sorted(changed.items()):
        if path.startswith("tests/behaviour/"):
            continue  # black-box PPE tests: the ppe job runs them, not this guard
        try:
            new_tests = test_sources(git("show", f"{head}:{path}"))
            old_tests = test_sources(git("show", f"{base}:{old}")) if old else {}
        except SyntaxError:
            continue  # mypy reports the syntax error
        for name, dump in new_tests.items():
            if old_tests.get(name) != dump:
                ids.append(f"{path}::{name}")
    return ids


def flake_failures(ids: list[str]) -> list[str]:
    if not ids:
        return []
    env = {**os.environ, "CI": "true"}
    for n in range(1, RUNS + 1):
        try:
            r = run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-m",
                    "not behaviour",
                    "-p",
                    "no:cacheprovider",
                    "-q",
                    *ids,
                ],
                env=env,
                timeout=RUN_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return [f"::error::flake guard: run {n} of {RUNS} hung for {RUN_TIMEOUT} s"]
        if r.returncode:
            return [
                f"::error::flake guard: run {n} of {RUNS} failed on the unmutated code\n"
                f"{r.stdout[-3000:]}{r.stderr[-1000:]}"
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
    args = ap.parse_args(argv)
    if args.write_baseline:
        return write_baseline()
    if not (args.base and args.head):
        ap.error("--base and --head are required")
    base_sha = git("merge-base", args.base, args.head).strip()
    changed = changed_files(base_sha, args.head)
    base = baseline_at(base_sha)
    failures = type_failures(changed, mypy_counts(sorted(changed)), base or {})
    head_file = ROOT / BASELINE_REL
    head_baseline = json.loads(head_file.read_text()) if head_file.exists() else {}
    failures += baseline_growth(head_baseline, base)
    failures += flake_failures(changed_tests(changed, base_sha, args.head))
    for f in failures:
        print(f)
    print(f"test-quality part 2: {len(changed)} changed test file(s), {len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
