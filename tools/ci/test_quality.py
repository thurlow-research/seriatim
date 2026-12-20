#!/usr/bin/env python3
"""Test-quality screen (#325, SPEC REQ-63). Standard library only.

    test_quality.py --base <sha> --head <sha>     check the test files the change adds or edits
    test_quality.py --all                         list every finding in tests/ (no baseline)
    test_quality.py --write-baseline              rewrite the committed baseline from tests/

A test can kill a mutant and still be a poor test. This screen flags the four shapes that
the 2026-12-15/16 mutant-killing trial found, over the Python test files a change adds or
modifies:

- W1 a wording assert: a `match=` keyword whose pattern is not a literal that appears in a
  line the change adds to the code under test, or an `assert` comparing against a string
  literal of 12 or more characters that contains a space;
- P1 a patch of a private name: `setattr`, `monkeypatch.setattr`, `patch` or `patch.object`
  on a target whose last component starts with `_` (dunder names are not private);
- N1 an object built with `__new__`, which skips its constructor;
- S1 a helper stub that raises under an `is None` check, inside a function that isn't a test.

A finding is allowed in two ways. A comment on its line, `# quality-ok: <reason> #<issue>`,
needs both a reason and an issue number; a bare marker fails. Or the finding is in the
committed baseline (`test_quality_baseline.json`), which records today's findings so the
existing tests aren't red: it maps `<path>::<rule>::<source line>` to a count, so editing
a line elsewhere in a file doesn't disturb it, but a new finding does fail.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("test_quality_baseline.json")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MARKER_RE = re.compile(r"#\s*quality-ok\b(.*)$")
VALID_MARKER_RE = re.compile(r"^:\s*\S.*\s#\d+\s*$")
PATCHERS = {"setattr", "patch", "object"}
MIN_WORDING = 12


def _name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _str(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _private_target(call: ast.Call) -> bool:
    """True when a patch call names a private attribute: its last dotted component."""
    fn = _name(call.func)
    if fn not in PATCHERS:
        return False
    if fn == "object" and not (
        isinstance(call.func, ast.Attribute) and _name(call.func.value) == "patch"
    ):
        return False
    strings = [s for s in (_str(a) for a in call.args[:2]) if s is not None]
    if any(
        kw.arg == "name" and (v := _str(kw.value)) is not None and _private(v)
        for kw in call.keywords
    ):
        return True
    if fn == "patch":
        return bool(strings) and _private(strings[0].rsplit(".", 1)[-1])
    # setattr(obj, "name", v) / patch.object(obj, "name"): the name is the second argument;
    # monkeypatch.setattr("pkg.mod._name", v): the dotted target is the first.
    first = _str(call.args[0]) if call.args else None
    if first is not None and "." in first:
        return _private(first.rsplit(".", 1)[-1])
    if len(call.args) >= 2 and (name := _str(call.args[1])) is not None:
        return _private(name)
    return (
        bool(call.args) and (t := _str(call.args[0])) is not None and _private(t.rsplit(".", 1)[-1])
    )


def _wordy(node: ast.AST) -> bool:
    """A string literal of MIN_WORDING or more characters with a space, also inside a
    list, tuple or set, or in the constant parts of an f-string."""
    parts = [node, *ast.walk(node)] if isinstance(node, ast.List | ast.Tuple | ast.Set) else [node]
    for part in parts:
        s = _str(part)
        if s is not None and len(s) >= MIN_WORDING and " " in s:
            return True
        if isinstance(part, ast.JoinedStr) and _wordy(
            ast.Constant("".join(v.value for v in part.values if isinstance(v, ast.Constant)))
        ):
            return True
    return False


def _wording(node: ast.Compare) -> bool:
    return any(_wordy(side) for side in [node.left, *node.comparators])


def _match_ok(call_kw: ast.keyword, added: str) -> bool:
    pattern = _str(call_kw.value)
    if pattern is None:
        return False
    bare = re.sub(r"\\(.)", r"\1", pattern).removeprefix("^").removesuffix("$")
    return pattern in added or bare in added


def scan(source: str, added: str = "") -> list[tuple[int, str]]:
    """Return (line, rule) findings for one test file's source."""
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if _private_target(node):
                found.append((node.lineno, "P1"))
            if _name(node.func) == "__new__":
                found.append((node.lineno, "N1"))
            for kw in node.keywords:
                if (
                    kw.arg == "match"
                    and _name(node.func) in ("raises", "warns")
                    and not _match_ok(kw, added)
                ):
                    found.append((kw.value.lineno, "W1"))
        elif isinstance(node, ast.Assert):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Compare) and _wording(sub):
                    found.append((sub.lineno, "W1"))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name.startswith("test_"):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.If)
                    and isinstance(sub.test, ast.Compare)
                    and len(sub.test.ops) == 1
                    and isinstance(sub.test.ops[0], ast.Is)
                    and isinstance(sub.test.comparators[0], ast.Constant)
                    and sub.test.comparators[0].value is None
                    and any(isinstance(s, ast.Raise) for s in sub.body)
                ):
                    found.append((sub.lineno, "S1"))
    return sorted(set(found))


def comment_of(line: str) -> str:
    """The comment on a source line, or '' (a '#' inside a string literal isn't one)."""
    try:
        for tok in tokenize.generate_tokens(io.StringIO(line.strip() + "\n").readline):
            if tok.type == tokenize.COMMENT:
                return tok.string
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # a line of a multi-line statement may not tokenize alone: use the text after the last '#'
        return "#" + line.rpartition("#")[2] if "#" in line else ""
    return ""


def annotated(line: str) -> str:
    """'' (no marker), 'ok' (valid marker) or 'bare' (marker without a reason and an issue)."""
    m = MARKER_RE.search(comment_of(line))
    if not m:
        return ""
    return "ok" if VALID_MARKER_RE.match(m.group(1)) else "bare"


def key(path: str, rule: str, line: str) -> str:
    return f"{path}::{rule}::{line.strip()}"


def findings(path: str, source: str, added: str = "") -> tuple[Counter[str], list[str]]:
    """Unannotated findings as a Counter of baseline keys, and any bare-marker errors."""
    lines = source.splitlines()
    counts: Counter[str] = Counter()
    errors: list[str] = []
    for lineno, rule in scan(source, added):
        text = lines[lineno - 1]
        mark = annotated(text)
        if mark == "ok":
            continue
        if mark == "bare":
            errors.append(f"{path}:{lineno}: {rule}: a quality-ok marker needs a reason and #N")
            continue
        counts[key(path, rule, text)] += 1
    return counts, errors


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, check=False, cwd=ROOT)
    if r.returncode:
        raise SystemExit(f"::error::git {args[0]} failed: {r.stderr}")
    return r.stdout


def base_baseline(base: str) -> dict[str, int]:
    """The baseline as the base commit has it: a change can't add to its own allowance."""
    r = subprocess.run(
        ["git", "show", f"{base}:{BASELINE.relative_to(ROOT).as_posix()}"],
        capture_output=True, text=True, check=False, cwd=ROOT,
    )  # fmt: skip
    return json.loads(r.stdout) if r.returncode == 0 else {}


def test_files() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("*.py"))


def added_code(base: str, head: str) -> str:
    """The lines the change adds to Python files outside tests/ (the code under test)."""
    patch = git("diff", "--no-color", "-U0", f"{base}...{head}", "--", "*.py", ":(exclude)tests")
    return "\n".join(
        ln[1:] for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    )


def changed_tests(base: str, head: str) -> dict[str, str]:
    """New path -> the path it had in the base (itself, unless the file was renamed)."""
    out = git("diff", "--name-status", "--diff-filter=AMR", f"{base}...{head}", "--", "tests/*.py")
    paths: dict[str, str] = {}
    for row in out.splitlines():
        cols = row.split("\t")
        if cols[0].startswith("R"):
            paths[cols[2]] = cols[1]
        elif len(cols) == 2:
            paths[cols[1]] = cols[1]
    return paths


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def check(paths: list[str] | dict[str, str], added: str, baseline: dict[str, int]) -> list[str]:
    """Findings not allowed by the baseline; a renamed file is read under its old path's keys."""
    errors: list[str] = []
    for path in paths:
        old = paths[path] if isinstance(paths, dict) else path
        counts, bad = findings(path, read(path), added)
        errors.extend(bad)
        for k, n in sorted(counts.items()):
            if n > baseline.get(k.replace(path, old, 1), 0):
                _, rule, text = k.split("::", 2)
                errors.append(f"{path}: {rule} not in the baseline: {text}")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    a = ap.parse_args(argv)
    if a.write_baseline or a.all:
        total: Counter[str] = Counter()
        for path in test_files():
            counts, _ = findings(path, read(path))
            total.update(counts)
        if a.all:
            for k, n in sorted(total.items()):
                print(f"{n} {k}")
            return 0
        BASELINE.write_text(json.dumps(dict(sorted(total.items())), indent=1) + "\n")
        print(f"wrote {len(total)} baseline entries")
        return 0
    if not (a.base and a.head and SHA_RE.fullmatch(a.base) and SHA_RE.fullmatch(a.head)):
        print("::error::--base and --head must be 40-character commit SHAs")
        return 1
    baseline = base_baseline(a.base)
    paths = changed_tests(a.base, a.head)
    errors = check(paths, added_code(a.base, a.head), baseline)
    print(f"test-quality: {len(paths)} changed test files, {len(errors)} findings")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
