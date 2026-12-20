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
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).resolve().with_name("test_quality_baseline.json")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MARKER_RE = re.compile(r"#\s*quality-ok\b(.*)$")
VALID_MARKER_RE = re.compile(r"^:\s*\S.*\s#\d+\s*$")
MIN_WORDING = 12


def _name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _str(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _arg(call: ast.Call, index: int, keyword: str) -> ast.AST | None:
    """The argument bound to a parameter: positional `index`, or the keyword."""
    leading = call.args[: index + 1]
    if len(leading) > index and not any(isinstance(a, ast.Starred) for a in leading):
        return leading[index]  # a `*args` at or before `index` shifts the positions: unknown
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _private_target(call: ast.Call, patch_aliases: frozenset[str] | set[str] = frozenset()) -> bool:
    """True when a patch call names a private attribute, bound by each API's own signature:
    patch(target, ...), patch.object(target, attribute, ...), setattr(obj, name, value) and
    monkeypatch.setattr(target, name, value) (whose target may be a dotted string).
    `patch_aliases` are the names `unittest.mock.patch` is imported under in scope."""
    func = call.func
    fn = _name(func)

    def is_patch(node: ast.AST) -> bool:
        return _name(node) == "patch" or (isinstance(node, ast.Name) and node.id in patch_aliases)

    if is_patch(func):
        target = _str(_arg(call, 0, "target") or ast.Pass())
        return target is not None and _private(target.rsplit(".", 1)[-1])
    if fn == "object" and isinstance(func, ast.Attribute) and is_patch(func.value):
        attribute = _str(_arg(call, 1, "attribute") or ast.Pass())
        return attribute is not None and _private(attribute)
    if fn == "setattr":
        first = _str(_arg(call, 0, "target") or ast.Pass())
        if first is not None and "." in first:
            return _private(first.rsplit(".", 1)[-1])
        name = _str(_arg(call, 1, "name") or ast.Pass())
        return name is not None and _private(name)
    return False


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


def _literal(pattern: str) -> str | None:
    """The text a regex matches when it is only literal characters: optional `^` and `$`
    anchors and backslash-escaped punctuation. None for anything else (a dot, a class, a
    group, a quantifier, an escape such as \\d) and for an empty or multi-line result."""
    s = pattern.removeprefix("^")
    out: list[str] = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\":
            if i + 1 >= len(s) or s[i + 1].isalnum():
                return None
            out.append(s[i + 1])
            i += 2
        elif c == "$" and i == len(s) - 1:
            i += 1
        elif c in ".^$*+?{}[]|()":
            return None
        else:
            out.append(c)
            i += 1
    text = "".join(out)
    return text if text and "\n" not in text else None


def _match_ok(call_kw: ast.keyword, added: str) -> bool:
    """A `match=` is allowed only for a plain literal (see `_literal`) that one line the
    change adds contains: a regex is not a literal, an empty pattern matches anything, and a
    pattern joined from two added lines is not a line the change added."""
    pattern = _str(call_kw.value)
    literal = None if pattern is None else _literal(pattern)
    return literal is not None and any(literal in line for line in added.split("\n"))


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
    """`x is None` or `None is x`, alone or as one operand of an `and` (which still needs it)."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_none_check(v) for v in test.values)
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


def _scope_aliases(scope: ast.AST) -> tuple[set[str], set[str]]:
    """The names `pytest.raises`/`warns` and `unittest.mock.patch` are imported under
    (`from pytest import raises as r`) in a scope's own body, not in a function nested in it."""
    raisers: set[str] = set()
    patchers: set[str] = set()
    for n in _own_nodes(scope):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                if a.asname and n.module == "pytest" and a.name in ("raises", "warns"):
                    raisers.add(a.asname)
                if a.asname and n.module == "unittest.mock" and a.name == "patch":
                    patchers.add(a.asname)
    return raisers, patchers


def _scan(source: str, added: str = "") -> list[tuple[int, str, int]]:
    """(first line, rule, last line) findings for one test file's source. An alias binds only
    in the scope that imports it, and only as a bare name: `client.check(...)` is not `check`."""
    tree = ast.parse(normalize(source))
    found: list[tuple[int, str, int]] = []
    stack: list[tuple[ast.AST, frozenset[str], frozenset[str]]] = [(tree, frozenset(), frozenset())]
    while stack:
        node, raisers, patchers = stack.pop()
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef):
            r, p = _scope_aliases(node)
            raisers, patchers = raisers | r, patchers | p
        for child in ast.iter_child_nodes(node):
            stack.append((child, raisers, patchers))
        if isinstance(node, ast.Call):
            if _private_target(node, patchers):
                found.append((node.lineno, "P1", node.lineno))
            if _name(node.func) == "__new__":
                found.append((node.lineno, "N1", node.lineno))
            is_raiser = _name(node.func) in ("raises", "warns") or (
                isinstance(node.func, ast.Name) and node.func.id in raisers
            )
            for kw in node.keywords:
                if kw.arg == "match" and is_raiser and not _match_ok(kw, added):
                    found.append((kw.value.lineno, "W1", kw.value.end_lineno or kw.value.lineno))
        elif isinstance(node, ast.Assert):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Compare) and _wording(sub):
                    found.append((sub.lineno, "W1", sub.end_lineno or sub.lineno))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name.startswith("test_"):
                continue
            for sub in _own_nodes(node):
                if isinstance(sub, ast.If) and _none_check(sub.test) and _raises(sub.body):
                    found.append((sub.lineno, "S1", sub.lineno))
    return sorted(set(found))


def scan(source: str, added: str = "") -> list[tuple[int, str]]:
    """Return (line, rule) findings for one test file's source."""
    return [(line, rule) for line, rule, _ in _scan(source, added)]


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
    for lineno, rule, end in _scan(source, added):
        if marks.get(lineno) in ("ok", "bare"):
            continue
        # A finding that spans lines is keyed on all of them, so changing its wording on a
        # continuation line changes the key (an unchanged first line must not keep it).
        counts[key(path, rule, " ".join(ln.strip() for ln in lines[lineno - 1 : end]))] += 1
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


_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")


def _references(source: str) -> set[tuple[str, ...]]:
    """The dotted names a test module refers to as code: what it imports, and the dotted
    strings it passes to a call (a patch target such as "pkg.mod.func")."""
    refs: set[tuple[str, ...]] = set()
    for n in ast.walk(ast.parse(normalize(source))):
        if isinstance(n, ast.Import):
            refs.update(tuple(a.name.split(".")) for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            base = tuple(n.module.split("."))
            refs.add(base)
            refs.update(base + (a.name,) for a in n.names)
        elif isinstance(n, ast.Call):
            for v in [*n.args, *(k.value for k in n.keywords)]:
                text = _str(v)
                if text is not None and _DOTTED_RE.fullmatch(text):
                    refs.add(tuple(text.split(".")))
    return refs


def added_for(source: str, added: dict[str, str]) -> str:
    """The added code of the files a test module names: what it imports and patches says
    which code it tests, so an added line elsewhere, or a mention of a file's name in a
    comment or an unrelated import, does not excuse its wording. A reference names a file
    when its leading parts are the file's trailing module path (`pkg.mod.func` -> pkg/mod.py)."""
    refs = _references(source)
    texts = []
    for path, text in added.items():
        parts = list(Path(path).with_suffix("").parts)
        if parts and parts[-1] == "__init__":
            parts.pop()
        if any(
            tuple(parts[-k:]) == ref[:k]
            for ref in refs
            for k in range(1, min(len(ref), len(parts)) + 1)
        ):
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


def _decode(data: bytes) -> str:
    """Python source as Python reads it: its declared encoding, and a BOM is not text."""
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    return data.decode(encoding)


def read(path: str) -> str:
    """A test file from the working tree."""
    return _decode((ROOT / path).read_bytes())


def read_at(rev: str, path: str) -> str:
    """A test file as the commit `rev` has it, whatever tree is checked out."""
    r = subprocess.run(
        ["git", "show", f"{rev}:{path}"], capture_output=True, check=False, cwd=ROOT
    )  # fmt: skip
    if r.returncode:
        raise SystemExit(
            f"::error::git show {rev}:{path} failed: {r.stderr.decode(errors='replace')}"
        )
    return _decode(r.stdout)


def check(
    paths: list[str] | dict[str, str],
    added: dict[str, str],
    baseline: dict[str, int],
    head_baseline: dict[str, int] | None = None,
    reader: Callable[[str], str] = read,
) -> list[str]:
    """Findings not allowed by the baseline. A renamed file is read under its old path's
    keys, and the head's baseline must carry those entries to the new path (else the file's
    allowance would be lost on its next edit): they may move, never grow."""
    errors: list[str] = []
    for path in paths:
        old = paths[path] if isinstance(paths, dict) else path
        source = reader(path)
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


def code_text() -> str:
    """Every tracked Python file outside tests/, as one text: the code a test may assert on."""
    names = git("ls-files", "-z", "--", "*.py", ":(exclude)tests").split("\0")
    return "\n".join(read(n) for n in names if n and (ROOT / n).is_file())


def scan_tree(added: str = "") -> Counter[str]:
    """The baseline keys of every finding in tests/. `added` is the code a `match=` may cite."""
    total: Counter[str] = Counter()
    for path in test_files():
        counts, _ = findings(path, read(path), added)
        total.update(counts)
    return total


def snapshot_drift(
    baseline: dict[str, int], total: Counter[str], excused: Counter[str]
) -> list[str]:
    """How the committed baseline differs from the tree. Every baseline entry must still be
    there with its count (else it is stale or hides a new finding), and a finding that is not
    in the baseline must be one the code excuses: a `match=` change a PR made is allowed by
    the PR check, and the baseline need not carry it. `total` is the scan without added code,
    `excused` the scan with all the code."""
    errors = [
        f"baseline has {n} of {k!r}, the tests have {total[k]}"
        for k, n in sorted(baseline.items())
        if total[k] != n
    ]
    errors += [
        f"a finding the baseline lacks: {k}"
        for k, n in sorted(excused.items())
        if n > baseline.get(k, 0)
    ]
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    a = ap.parse_args(argv)
    if a.write_baseline or a.all:
        total = scan_tree()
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
    errors = check(
        paths,
        added_code(a.base, a.head),
        baseline,
        head_baseline_of(a.head),
        lambda p: read_at(a.head, p),
    )
    print(f"test-quality: {len(paths)} changed test files, {len(errors)} findings")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
