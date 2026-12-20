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


def _arg(call: ast.Call, index: int, keyword: str) -> ast.AST | None:
    """The argument bound to a parameter: positional `index`, or the keyword."""
    if len(call.args) > index and not isinstance(call.args[index], ast.Starred):
        return call.args[index]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _private_target(call: ast.Call) -> bool:
    """True when a patch call names a private attribute, bound by each API's own signature:
    patch(target, ...), patch.object(target, attribute, ...), setattr(obj, name, value) and
    monkeypatch.setattr(target, name, value) (whose target may be a dotted string)."""
    fn = _name(call.func)
    if fn not in PATCHERS:
        return False
    if fn == "patch":
        target = _str(_arg(call, 0, "target") or ast.Pass())
        return target is not None and _private(target.rsplit(".", 1)[-1])
    if fn == "object":
        if not (isinstance(call.func, ast.Attribute) and _name(call.func.value) == "patch"):
            return False
        attribute = _str(_arg(call, 1, "attribute") or ast.Pass())
        return attribute is not None and _private(attribute)
    first = _str(_arg(call, 0, "target") or ast.Pass())
    if first is not None and "." in first:
        return _private(first.rsplit(".", 1)[-1])
    name = _str(_arg(call, 1, "name") or ast.Pass())
    return name is not None and _private(name)


def _strings(node: ast.AST) -> list[str]:
    """The string literals a comparison operand holds: the operand itself, the elements of a
    list, tuple or set, the keys and values of a dict, and the constant parts of an f-string.
    A call is not descended into: its arguments are not what is compared."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, ast.JoinedStr):
        return [
            "".join(
                v.value
                for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
        ]
    if isinstance(node, ast.List | ast.Tuple | ast.Set):
        return [s for e in node.elts for s in _strings(e)]
    if isinstance(node, ast.Dict):
        return [s for e in [*node.keys, *node.values] if e is not None for s in _strings(e)]
    return []


def _wording(node: ast.Compare) -> bool:
    return any(
        len(s) >= MIN_WORDING and " " in s
        for side in [node.left, *node.comparators]
        for s in _strings(side)
    )


def _match_ok(call_kw: ast.keyword, added: str) -> bool:
    """A `match=` is allowed only for a plain literal (optionally anchored, with escaped
    punctuation) that a line the change adds contains: a regex class or escape such as \\d is
    not a literal, and an empty pattern matches anything."""
    pattern = _str(call_kw.value)
    if pattern is None or re.search(r"\\[A-Za-z0-9]", pattern):
        return False
    bare = re.sub(r"\\(.)", r"\1", pattern).removeprefix("^").removesuffix("$")
    return bool(bare) and bare in added


def _own_nodes(fn: ast.AST) -> list[ast.AST]:
    """The nodes of a function's own body, not those of a function or lambda nested in it."""
    out: list[ast.AST] = []
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        out.append(node)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))
    return out


def _raises(body: list[ast.stmt]) -> bool:
    """True when a statement list raises in its own scope, however deeply it is nested."""
    for stmt in body:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(stmt, ast.Raise) or any(isinstance(n, ast.Raise) for n in _own_nodes(stmt)):
            return True
    return False


def _none_check(test: ast.expr) -> bool:
    """`x is None` or `None is x`."""
    return (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and any(
            isinstance(s, ast.Constant) and s.value is None for s in (test.left, *test.comparators)
        )
    )


def normalize(source: str) -> str:
    """Python's own line boundaries (\\n, \\r\\n, \\r); str.splitlines() also splits on U+2028."""
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _raise_aliases(tree: ast.AST) -> set[str]:
    """Names `raises` or `warns` is imported under, as in `from pytest import raises as r`."""
    return {
        a.asname
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module == "pytest"
        for a in n.names
        if a.asname and a.name in ("raises", "warns")
    }


def scan(source: str, added: str = "") -> list[tuple[int, str]]:
    """Return (line, rule) findings for one test file's source."""
    tree = ast.parse(normalize(source))
    raisers = {"raises", "warns"} | _raise_aliases(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if _private_target(node):
                found.append((node.lineno, "P1"))
            if _name(node.func) == "__new__":
                found.append((node.lineno, "N1"))
            for kw in node.keywords:
                if kw.arg == "match" and _name(node.func) in raisers and not _match_ok(kw, added):
                    found.append((kw.value.lineno, "W1"))
        elif isinstance(node, ast.Assert):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Compare) and _wording(sub):
                    found.append((sub.lineno, "W1"))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name.startswith("test_"):
                continue
            own = _own_nodes(node)
            for sub in own:
                if isinstance(sub, ast.If) and _none_check(sub.test) and _raises(sub.body):
                    found.append((sub.lineno, "S1"))
    return sorted(set(found))


def comments(source: str) -> dict[int, str]:
    """Line number -> the comment token on it, from tokenizing the whole file (so a '#' in a
    string, even a multi-line one, is never a comment)."""
    out: dict[int, str] = {}
    for tok in tokenize.generate_tokens(io.StringIO(normalize(source)).readline):
        if tok.type == tokenize.COMMENT:
            out[tok.start[0]] = tok.string
    return out


def mark_of(comment: str) -> str:
    """'' (no marker), 'ok' (valid marker) or 'bare' (marker without a reason and an issue)."""
    m = MARKER_RE.search(comment)
    if not m:
        return ""
    return "ok" if VALID_MARKER_RE.match(m.group(1)) else "bare"


def key(path: str, rule: str, line: str) -> str:
    return f"{path}::{rule}::{line.strip()}"


def findings(path: str, source: str, added: str = "") -> tuple[Counter[str], list[str]]:
    """Unannotated findings as a Counter of baseline keys, and the bare-marker errors (any
    bare marker in the file, whether or not a finding is on its line)."""
    lines = normalize(source).split("\n")
    marks = {n: mark_of(c) for n, c in comments(source).items()}
    counts: Counter[str] = Counter()
    errors = [
        f"{path}:{n}: a quality-ok marker needs a reason and #N"
        for n, m in sorted(marks.items())
        if m == "bare"
    ]
    for lineno, rule in scan(source, added):
        if marks.get(lineno) in ("ok", "bare"):
            continue
        counts[key(path, rule, lines[lineno - 1])] += 1
    return counts, errors


def git(*args: str) -> str:
    r = subprocess.run(
        ["git", *args],
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        cwd=ROOT,
    )
    if r.returncode:
        raise SystemExit(f"::error::git {args[0]} failed: {r.stderr}")
    return r.stdout


def base_baseline(base: str) -> dict[str, int]:
    """The baseline as the base commit has it: a change can't add to its own allowance."""
    r = subprocess.run(
        ["git", "show", f"{base}:{BASELINE.relative_to(ROOT).as_posix()}"],
        capture_output=True, encoding="utf-8", errors="surrogateescape", check=False, cwd=ROOT,
    )  # fmt: skip
    return json.loads(r.stdout) if r.returncode == 0 else {}


def test_files() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("*.py"))


def added_code(base: str, head: str) -> dict[str, str]:
    """File -> the lines the change adds to a Python file outside tests/ (the code under test).
    Comment lines don't count: a comment is not code a test can assert on."""
    patch = git(
        "-c", "core.quotepath=false", "diff", "--no-color", "-U0", f"{base}...{head}",
        "--", "*.py", ":(exclude)tests",
    )  # fmt: skip
    files: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_hunk = False
    for ln in patch.split("\n"):
        if ln.startswith("diff --git "):
            in_hunk, current = False, None
        elif not in_hunk and ln.startswith("+++ "):
            current = files.setdefault(ln[4:].removeprefix("b/"), [])
        elif ln.startswith("@@"):
            in_hunk = True
        elif in_hunk and current is not None and ln.startswith("+"):
            if not ln[1:].lstrip().startswith("#"):
                current.append(ln[1:])
    return {f: "\n".join(lines) for f, lines in files.items()}


def added_for(source: str, added: dict[str, str]) -> str:
    """The added code of the files a test module names: its imports and patch targets say
    which code it tests, so an added line elsewhere does not excuse its wording."""
    texts = []
    for path, text in added.items():
        p = Path(path)
        stem = p.parent.name if p.stem == "__init__" else p.stem
        if re.search(rf"\b{re.escape(stem)}\b", source):
            texts.append(text)
    return "\n".join(texts)


def changed_tests(base: str, head: str) -> dict[str, str]:
    """New path -> the path it had in the base (itself, unless the file was renamed).
    NUL-delimited, so a path Git would quote (non-ASCII, a quote) is read as it is."""
    out = git(
        "diff",
        "-z",
        "-M",
        "--name-status",
        "--diff-filter=AMR",
        f"{base}...{head}",
        "--",
        "tests/*.py",
    )
    cols = out.split("\0")
    paths: dict[str, str] = {}
    i = 0
    while i < len(cols) and cols[i]:
        if cols[i].startswith("R"):
            paths[cols[i + 2]] = cols[i + 1]
            i += 3
        else:
            paths[cols[i + 1]] = cols[i + 1]
            i += 2
    return paths


def read(path: str) -> str:
    """A Python source file as Python reads it: its declared encoding, and a BOM is not text."""
    with tokenize.open(ROOT / path) as f:
        return f.read()


def check(
    paths: list[str] | dict[str, str],
    added: dict[str, str],
    baseline: dict[str, int],
    head_baseline: dict[str, int] | None = None,
) -> list[str]:
    """Findings not allowed by the baseline. A renamed file is read under its old path's
    keys, and the head's baseline must carry those entries to the new path (else the file's
    allowance would be lost on its next edit): they may move, never grow."""
    errors: list[str] = []
    for path in paths:
        old = paths[path] if isinstance(paths, dict) else path
        source = read(path)
        counts, bad = findings(path, source, added_for(source, added))
        errors.extend(bad)
        for k, n in sorted(counts.items()):
            _, rule, text = k.split("::", 2)
            if n > baseline.get(k.replace(path, old, 1), 0):
                errors.append(f"{path}: {rule} not in the baseline: {text}")
            elif (
                head_baseline is not None
                and old != path
                and not (baseline.get(k.replace(path, old, 1), 0) >= head_baseline.get(k, 0) >= n)
            ):
                errors.append(
                    f"{path}: {rule} moved from {old}: run test_quality.py --write-baseline "
                    f"so the baseline carries exactly it: {text}"
                )
    return errors


def head_baseline_of(head: str) -> dict[str, int]:
    r = subprocess.run(
        ["git", "show", f"{head}:{BASELINE.relative_to(ROOT).as_posix()}"],
        capture_output=True, encoding="utf-8", errors="surrogateescape", check=False, cwd=ROOT,
    )  # fmt: skip
    return json.loads(r.stdout) if r.returncode == 0 else {}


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
    baseline = base_baseline(git("merge-base", a.base, a.head).strip())
    paths = changed_tests(a.base, a.head)
    errors = check(paths, added_code(a.base, a.head), baseline, head_baseline_of(a.head))
    print(f"test-quality: {len(paths)} changed test files, {len(errors)} findings")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
