#!/usr/bin/env python3
"""Test-quality screen (#325, SPEC REQ-63). Standard library only.

    test_quality.py --base <sha> --head <sha>     check the test files the change adds or edits
    test_quality.py --all                         list every finding in tests/ (no baseline)
    test_quality.py --write-baseline              create the baseline from tests/ (the rollout)
    test_quality.py --refresh-baseline --base <sha> --head <sha>
                                                  shrink it, or follow a rename; never grow it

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
existing tests aren't red: it maps `<path>::<rule>::[<test or helper>] <source line>` to a
count, so editing a line elsewhere in a file doesn't disturb it, but a new finding does fail.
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
from functools import cache, lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).resolve().with_name("test_quality_baseline.json")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MARKER_RE = re.compile(r"#\s*quality-ok\b(.*)$")
VALID_MARKER_RE = re.compile(r"^:\s*\S.*\s#\d+\s*$")
MIN_WORDING = 12


def _name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _dotted(node: ast.AST) -> str:
    """`a.b.c` for a chain of attribute accesses on a name; "" for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = _dotted(node.value)
        return f"{head}.{node.attr}" if head else ""
    return ""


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


MONKEYPATCH_NAMES = ("monkeypatch", "mp", "m", "mpatch")


def _private_target(
    call: ast.Call,
    patch_aliases: frozenset[str] | set[str] = frozenset(),
    shadow: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """True when a patch call names a private attribute, bound by each API's own signature:
    patch(target, ...), patch.object(target, attribute, ...), setattr(obj, name, value) and
    monkeypatch.setattr(target, name, value) (whose target may be a dotted string).
    `patch_aliases` are the names `unittest.mock.patch` is imported under in scope, and
    `@name` for each name the `unittest.mock` module is imported under. `shadow` are the names
    an enclosing function binds itself (a parameter named `patch` is not the patch API)."""
    func = call.func
    fn = _name(func)

    def is_patch(node: ast.AST) -> bool:
        """`patch`, an imported alias of it, or `mock.patch` / `unittest.mock.patch`: not any
        object's `.patch` method (an HTTP client's `client.patch("_route")`)."""
        if isinstance(node, ast.Name):
            return (node.id == "patch" and node.id not in shadow) or node.id in patch_aliases
        head = _dotted(node.value).split(".")[0] if isinstance(node, ast.Attribute) else ""
        return (
            isinstance(node, ast.Attribute)
            and node.attr == "patch"
            and head not in shadow
            and (
                _dotted(node.value) in ("mock", "unittest.mock")
                or (isinstance(node.value, ast.Name) and f"@{node.value.id}" in patch_aliases)
            )
        )

    if is_patch(func):
        target = _str(_arg(call, 0, "target") or ast.Pass())
        return target is not None and _private(target.rsplit(".", 1)[-1])
    if fn == "object" and isinstance(func, ast.Attribute) and is_patch(func.value):
        attribute = _str(_arg(call, 1, "attribute") or ast.Pass())
        return attribute is not None and _private(attribute)
    builtin = isinstance(func, ast.Name) and fn == "setattr" and fn not in shadow
    on_monkeypatch = (
        isinstance(func, ast.Attribute)
        and fn == "setattr"
        and _dotted(func.value).rsplit(".", 1)[-1] in MONKEYPATCH_NAMES
    )
    if builtin or on_monkeypatch:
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
    """A test that needs an `x is None` link: `x is None` or `None is x`, anywhere in a
    chained comparison (`x is None is y` needs both), alone or as one operand of an `and`."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_none_check(v) for v in test.values)
    if not isinstance(test, ast.Compare):
        return False
    operands = [test.left, *test.comparators]
    return any(
        isinstance(op, ast.Is)
        and any(
            isinstance(o, ast.Constant) and o.value is None for o in (operands[i], operands[i + 1])
        )
        for i, op in enumerate(test.ops)
    )


def normalize(source: str) -> str:
    """Python's own line boundaries (\\n, \\r\\n, \\r); str.splitlines() also splits on U+2028."""
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _scope_aliases(scope: ast.AST) -> tuple[frozenset[str], frozenset[str]]:
    """The names `pytest.raises`/`warns` and `unittest.mock.patch` are bound to by imports in
    a scope's own body (a module, function or class), not by a function or class nested in it.
    `@name` stands for a name a whole module is imported under (`import pytest as pt`,
    `import unittest.mock as mm`, `from unittest import mock as mm`)."""
    raisers: set[str] = set()
    patchers: set[str] = set()
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.asname and a.name == "pytest":
                    raisers.add(f"@{a.asname}")
                if a.asname and a.name == "unittest.mock":
                    patchers.add(f"@{a.asname}")
        elif isinstance(n, ast.ImportFrom):
            for a in n.names:
                if n.module == "pytest" and a.name in ("raises", "warns"):
                    raisers.add(a.asname or a.name)
                if n.module == "unittest.mock" and a.name == "patch":
                    patchers.add(a.asname or a.name)
                if n.module == "unittest" and a.name == "mock" and a.asname:
                    patchers.add(f"@{a.asname}")
        if not isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            stack.extend(ast.iter_child_nodes(n))
    return frozenset(raisers), frozenset(patchers)


def _without(aliases: frozenset[str] | set[str], names: set[str]) -> frozenset[str]:
    """The aliases whose bound name is not in `names` (an `@name` module alias binds `name`)."""
    return frozenset(a for a in aliases if a.removeprefix("@") not in names)


def _bound(fn: ast.FunctionDef | ast.AsyncFunctionDef, imports: bool = True) -> set[str]:
    """The names a function binds itself: its parameters, and what its own body assigns,
    defines and (with `imports`) imports (not what a nested class, comprehension or function
    binds). They shadow an outer alias of the same name."""
    a = fn.args
    names = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg] if x}
    scopes = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    stack: list[ast.AST] = list(fn.body)
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            names.add(n.id)
        elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(n.name)
            continue
        elif isinstance(n, (ast.Lambda, *scopes)):
            continue
        elif imports and isinstance(n, ast.Import | ast.ImportFrom):
            names.update((x.asname or x.name).split(".")[0] for x in n.names)
        stack.extend(ast.iter_child_nodes(n))
    return names


def _store_lines(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, int]:
    """Name -> the first line a function's own body assigns or defines it (imports excluded):
    an alias is the alias until then."""
    out: dict[str, int] = {}
    stack: list[ast.AST] = list(fn.body)
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            out[n.id] = min(out.get(n.id, n.lineno), n.lineno)
        elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            out[n.name] = min(out.get(n.name, n.lineno), n.lineno)
            continue
        elif isinstance(
            n, ast.Lambda | ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
        ):
            continue
        stack.extend(ast.iter_child_nodes(n))
    return out


def _scan(source: str, added: str = "") -> list[tuple[int, str, int, str]]:
    """(first line, rule, last line, owner) findings for one test file's source. The owner is
    the test or helper (with its class) that holds the finding. An alias binds only in the
    scope that imports it (a parameter or local of the same name hides it), and only as a bare
    name: `client.check(...)` is not `check`."""
    tree = ast.parse(normalize(source))
    found: list[tuple[int, str, int, str]] = []
    Scope = tuple[frozenset[str], frozenset[str]]
    Late = dict[str, int]
    Frame = tuple[ast.AST, frozenset[str], frozenset[str], str, Scope | None, frozenset[str], Late]
    stack: list[Frame] = [(tree, frozenset(), frozenset(), "", None, frozenset(), {})]
    while stack:
        node, raisers, patchers, owner, header_scope, shadow, late = stack.pop()
        enclosing = (shadow, late)  # what a decorator or default sees
        # decorators, defaults and annotations run outside the function: in the enclosing scope
        # (a method's, the class body's)
        outer = header_scope or (raisers, patchers)
        if isinstance(node, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef):
            r, p = _scope_aliases(node)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                hidden = _bound(node)
                raisers, patchers = _without(raisers, hidden), _without(patchers, hidden)
                # a function's own import is the alias until the function rebinds the name
                shadow = shadow | frozenset(_bound(node, imports=False) - set(_store_lines(node)))
                late = _store_lines(node)
            raisers, patchers = raisers | r, patchers | p
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            owner = f"{owner}.{node.name}" if owner else node.name
        header: list[ast.AST] = []
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            header = [*node.decorator_list, node.args, *([node.returns] if node.returns else [])]
        class_r, class_p = (
            _scope_aliases(node) if isinstance(node, ast.ClassDef) else (frozenset(), frozenset())
        )
        for child in ast.iter_child_nodes(node):
            inner = not any(child is h for h in header)
            scope = (raisers, patchers) if inner else outer
            class_scope = (scope[0] | class_r, scope[1] | class_p)
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                # a class body sees its own imports, and so do a method's header and a nested
                # class's header; the method's body does not
                stack.append((child, *scope, owner, class_scope, shadow | set(late), {}))
            else:
                stack.append(
                    (
                        child,
                        *class_scope,
                        owner,
                        None,
                        *(enclosing if not inner else (shadow, late)),
                    )
                )
        if isinstance(node, ast.Call):
            gone = {n for n, line in late.items() if line <= node.lineno}
            if _private_target(node, _without(patchers, gone), shadow | gone):
                found.append((node.lineno, "P1", node.end_lineno or node.lineno, owner))
            if _name(node.func) == "__new__":
                found.append((node.lineno, "N1", node.lineno, owner))
            f = node.func
            live = _without(raisers, gone)
            is_raiser = (isinstance(f, ast.Name) and f.id in live) or (
                isinstance(f, ast.Attribute)
                and f.attr in ("raises", "warns")
                and isinstance(f.value, ast.Name)
                and (
                    (f.value.id == "pytest" and "pytest" not in shadow | gone)
                    or f"@{f.value.id}" in live
                )
            )
            for kw in node.keywords:
                if kw.arg == "match" and is_raiser and not _match_ok(kw, added):
                    found.append((kw.lineno, "W1", kw.end_lineno or kw.lineno, owner))
        elif isinstance(node, ast.Assert):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Compare) and _wording(sub):
                    found.append((sub.lineno, "W1", sub.end_lineno or sub.lineno, owner))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name.startswith("test_"):
                continue
            for sub in _own_nodes(node):
                if isinstance(sub, ast.If) and _none_check(sub.test) and _raises(sub.body):
                    found.append((sub.lineno, "S1", sub.lineno, owner))
    return sorted(set(found))


def scan(source: str, added: str = "") -> list[tuple[int, str]]:
    """Return (line, rule) findings for one test file's source."""
    return [(line, rule) for line, rule, _, _ in _scan(source, added)]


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


def key(path: str, rule: str, line: str, owner: str = "") -> str:
    """`path::rule::[owner] source`: the owning test or helper is part of the key, so a finding
    moved from one test to another is a new finding, not the old one's allowance."""
    return f"{path}::{rule}::[{owner or '<module>'}] {line.strip()}"


@lru_cache(maxsize=256)
def _findings_cached(path: str, source: str, added: str) -> tuple[Counter[str], list[str]]:
    return findings(path, source, added)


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
    for lineno, rule, end, owner in _scan(source, added):
        if marks.get(lineno) in ("ok", "bare"):
            continue
        # A finding that spans lines is keyed on all of them, so changing its wording on a
        # continuation line changes the key (an unchanged first line must not keep it).
        text = " ".join(ln.strip() for ln in lines[lineno - 1 : end])
        counts[key(path, rule, text, owner)] += 1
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
    """The baseline as the base commit has it: a change can't add to its own allowance. {}
    when the base has none."""
    return base_baseline_or_none(base) or {}


def base_baseline_or_none(base: str) -> dict[str, int] | None:
    """The baseline at the base commit; None if the base has no baseline file (the rollout)."""
    r = subprocess.run(
        ["git", "show", f"{base}:{BASELINE.relative_to(ROOT).as_posix()}"],
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        cwd=ROOT,
    )
    return json.loads(r.stdout) if r.returncode == 0 else None


def test_files() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("*.py"))


HUNK_NEW_RE = re.compile(r"^@@ -\S+ \+(\d+)")


def _code_only(source: str, numbered: dict[int, str]) -> list[str]:
    """The given lines of source (line number -> text) without comments: a whole-line comment
    is dropped and an inline one is cut off, by the tokenizer, so a `#` inside a string stays.
    A file that doesn't tokenize gives no evidence at all."""
    try:
        cut = {
            tok.start[0]: tok.start[1]
            for tok in tokenize.generate_tokens(io.StringIO(normalize(source)).readline)
            if tok.type == tokenize.COMMENT
        }
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return []
    out = []
    for n, text in sorted(numbered.items()):
        kept = text[: cut[n]] if n in cut else text
        if kept.strip():
            out.append(kept)
    return out


_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, '"': 34, "\\": 92}


def _unquote(name: str) -> str:
    """A path as Git writes it in a diff header: C-quoted (`"a\\"b.py"`) when it holds a
    quote, a backslash or a control character, else as it is."""
    if not (len(name) >= 2 and name.startswith('"') and name.endswith('"')):
        return name
    body, out, i = name[1:-1], bytearray(), 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in _ESCAPES:
                out.append(_ESCAPES[nxt])
                i += 2
            elif nxt.isdigit():
                digits = body[i + 1 : i + 4]
                out.append(int(digits, 8) & 255)
                i += 1 + len(digits)
            else:
                out += c.encode()
                i += 1
        else:
            out += c.encode("utf-8", "surrogateescape")
            i += 1
    return out.decode("utf-8", "surrogateescape")


def added_code(
    base: str, head: str, source_at: Callable[[str], str] | None = None
) -> dict[str, str]:
    """File -> the lines the change adds to a Python file outside tests/ (the code under test),
    as the head has them. Comments don't count, whole-line or inline: a comment is not code a
    test can assert on. `source_at` reads a file at the head (default: `read_at(head, path)`)."""
    patch = git(
        "-c",
        "core.quotepath=false",
        "diff",
        "--no-color",
        "-U0",
        f"{base}...{head}",
        "--",
        "*.py",
        ":(exclude)tests",
    )
    files: dict[str, dict[int, str]] = {}
    current: dict[int, str] | None = None
    in_hunk = False
    line_no = 0
    for ln in patch.split("\n"):
        if ln.startswith("diff --git "):
            in_hunk, current = False, None
        elif not in_hunk and ln.startswith("+++ "):
            # a deleted file adds nothing (and has no head version to read)
            # Git ends the header of a path with a space in it with a tab
            name = _unquote(ln[4:].removesuffix("\t"))
            current = None if name == "/dev/null" else files.setdefault(name.removeprefix("b/"), {})
        elif ln.startswith("@@"):
            in_hunk = True
            m = HUNK_NEW_RE.match(ln)
            line_no = int(m.group(1)) if m else 0
        elif in_hunk and current is not None and ln.startswith("+"):
            current[line_no] = ln[1:]
            line_no += 1
    reader = source_at or (lambda path: read_at(head, path))
    return {f: "\n".join(_code_only(reader(f), numbered)) for f, numbered in files.items()}


_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")


@cache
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


def _module_paths(path: str, inits: set[str] | None = None) -> list[tuple[str, ...]]:
    """The dotted module paths a file can be imported by: through its package directories
    (each holding an `__init__.py`, so `node/seriatim_node/a.py` is `seriatim_node.a`), and
    from the repository root (a namespace package, `pkg/mod.py` is `pkg.mod`). A package's
    `__init__.py` is the package itself. Never a bare suffix: `second/first.py` is not `first`.
    `inits` is the set of directories that hold an `__init__.py` in the tree being judged (the
    head's, not the checkout's); None reads the checkout."""
    p = Path(path)
    own = [] if p.stem == "__init__" else [p.stem]
    rooted = (*p.parent.parts, *own)
    chain = list(own)
    d = p.parent
    packaged = False
    while d.parts and (
        d.as_posix() in inits if inits is not None else (ROOT / d / "__init__.py").is_file()
    ):
        chain.insert(0, d.name)
        d = d.parent
        packaged = True
    found = [rooted]
    if packaged:  # without a package directory the name `first` would need its dir on sys.path
        found.insert(0, tuple(chain))
    return [m for m in dict.fromkeys(found) if m]


def added_for(source: str, added: dict[str, str], inits: set[str] | None = None) -> str:
    """The added code of the files a test module names: what it imports and patches says
    which code it tests, so an added line elsewhere, or a mention of a file's name in a
    comment or an unrelated import, does not excuse its wording. A reference names a file
    when it starts with one of the file's whole module paths (`pkg.mod.func` names pkg/mod.py;
    `first.mod` does not name `second/first.py`)."""
    refs = _references(source)
    texts = []
    for path, text in added.items():
        if any(ref[: len(m)] == m for m in _module_paths(path, inits) for ref in refs):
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
    r = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, check=False, cwd=ROOT)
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
    unchanged: tuple[Callable[[str], str], Callable[[], dict[str, str]]] | None = None,
    inits: set[str] | None = None,
) -> list[str]:
    """Findings not allowed by the baseline. A renamed file is read under its old path's
    keys, and the head's baseline must carry those entries to the new path (else the file's
    allowance would be lost on its next edit): they may move, never grow."""
    errors: list[str] = []
    for path in paths:
        old = paths[path] if isinstance(paths, dict) else path
        source = reader(path)
        counts, bad = findings(path, source, added_for(source, added, inits))
        errors.extend(bad)
        for k, n in sorted(counts.items()):
            _, rule, text = k.split("::", 2)
            if n > baseline.get(k.replace(path, old, 1), 0):
                if _carried(k, n, path, old, source, unchanged, inits):
                    continue
                errors.append(f"{path}: {rule} not in the baseline: {text}")
            elif (
                head_baseline is not None
                and old != path
                and not (baseline.get(k.replace(path, old, 1), 0) >= head_baseline.get(k, 0) >= n)
            ):
                errors.append(
                    f"{path}: {rule} moved from {old}: run test_quality.py --refresh-baseline "
                    f"so the baseline carries exactly it: {text}"
                )
    return errors


def _carried(
    k: str,
    n: int,
    path: str,
    old: str,
    source: str,
    unchanged: tuple[Callable[[str], str], Callable[[], dict[str, str]]] | None,
    inits: set[str] | None = None,
) -> bool:
    """A finding the change did not write: the base's file has it too, and the head's code
    excuses it (a `match=` a PR before this one made valid). Editing another test in the
    file must not turn it into a failure. `unchanged` is (the base's file reader, the head's
    code as {path: text}, read when needed)."""
    if unchanged is None:
        return False
    base_reader, head_code_of = unchanged
    try:
        before, _ = _findings_cached(old, base_reader(old), "")
    except SystemExit:  # no such file at the base: the change wrote it
        return False
    if before.get(k.replace(path, old, 1), 0) < n:
        return False
    now, _ = _findings_cached(path, source, added_for(source, head_code_of(), inits))
    return now.get(k, 0) < n


def head_code(head: str) -> dict[str, str]:
    """File -> its text at the head, for every tracked Python file outside tests/, comments
    removed: the code a `match=` may cite."""
    names = git("ls-tree", "-r", "--name-only", "-z", head).split("\0")
    out: dict[str, str] = {}
    for name in names:
        if name.endswith(".py") and not name.startswith("tests/"):
            text = read_at(head, name)
            out[name] = "\n".join(_code_only(text, dict(enumerate(normalize(text).split("\n"), 1))))
    return out


def head_inits(head: str) -> set[str]:
    """The directories that hold an `__init__.py` at the head."""
    names = git("ls-tree", "-r", "--name-only", "-z", head).split("\0")
    return {n.rpartition("/")[0] for n in names if n.rsplit("/", 1)[-1] == "__init__.py"}


def tree_counts_at(rev: str) -> dict[str, int]:
    """The findings of every test file as `rev` has them, with no added code: with no baseline
    file at the base (the rollout), the findings the tests already had are the allowance."""
    names = git("ls-tree", "-r", "--name-only", "-z", rev, "--", "tests").split("\0")
    total: Counter[str] = Counter()
    for name in names:
        if name.endswith(".py"):
            total.update(findings(name, read_at(rev, name))[0])
    return dict(total)


def head_baseline_of(head: str) -> dict[str, int]:
    r = subprocess.run(
        ["git", "show", f"{head}:{BASELINE.relative_to(ROOT).as_posix()}"],
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        cwd=ROOT,
    )
    return json.loads(r.stdout) if r.returncode == 0 else {}


def code_texts() -> dict[str, str]:
    """Every tracked Python file outside tests/ -> its text without comments: the code a test
    may assert on, kept per file so each test sees only the files it refers to."""
    names = git("ls-files", "-z", "--", "*.py", ":(exclude)tests").split("\0")
    return {
        n: "\n".join(_code_only(t, dict(enumerate(normalize(t).split("\n"), 1))))
        for n in names
        if n and (ROOT / n).is_file()
        for t in [read(n)]
    }


def scan_tree(added: dict[str, str] | None = None, errors: list[str] | None = None) -> Counter[str]:
    """The baseline keys of every finding in tests/. `added` is the code a `match=` may cite,
    by file: each test module is judged against the files it refers to, as the PR check does.
    A bare marker is an error wherever it stands: they are appended to `errors`."""
    total: Counter[str] = Counter()
    for path in test_files():
        source = read(path)
        counts, bad = findings(path, source, added_for(source, added) if added else "")
        total.update(counts)
        if errors is not None:
            errors.extend(bad)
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


def baseline_growth(
    base: dict[str, int] | None, head: dict[str, int], renamed: dict[str, str]
) -> list[str]:
    """Entries the head's baseline has that the base's does not allow: a count above the
    base's, or a new key that isn't the base's entry moved to the new path of a rename. With
    no baseline file at the base (None: the rollout that creates it) nothing is checked; an
    empty one allows nothing."""
    if base is None:
        return []
    errors = []
    for k, n in sorted(head.items()):
        path = k.split("::", 1)[0]
        old = renamed.get(path, path)
        if n > base.get(k.replace(path, old, 1), 0):
            errors.append(f"the baseline gains {n} of {k!r}: it may only shrink or move")
    return errors


def refreshed(
    existing: dict[str, int], total: Counter[str], renamed: dict[str, str]
) -> dict[str, int]:
    """An ordinary refresh of the baseline: each existing entry, at its count or the tree's
    if that is lower, on the new path if its file was renamed; nothing new is added. An
    allowance never grows outside the rollout."""
    out: dict[str, int] = {}
    moved = {old: new for new, old in renamed.items()}
    for k, n in existing.items():
        path = k.split("::", 1)[0]
        new_key = k.replace(path, moved.get(path, path), 1)
        have = min(n, total.get(new_key, 0))
        if have:
            out[new_key] = have
    return dict(sorted(out.items()))


def tree_drift(baseline: dict[str, int]) -> list[str]:
    """How `baseline` differs from the tests as they are: the scan without added code must
    match it exactly, except for findings the code in the tree excuses. A bare marker anywhere
    in tests/ is reported too."""
    bad: list[str] = []
    drift = snapshot_drift(baseline, scan_tree(errors=bad), scan_tree(code_texts()))
    return bad + drift


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base")
    ap.add_argument("--head")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--refresh-baseline", action="store_true")
    a = ap.parse_args(argv)
    if a.write_baseline or a.all:
        bad: list[str] = []
        total = scan_tree(errors=bad)
        if a.all:
            for k, n in sorted(total.items()):
                print(f"{n} {k}")
            for e in bad:
                print(f"::error::{e}")
            return 1 if bad else 0
        if BASELINE.exists():
            print(
                "::error::the baseline exists: --write-baseline is the rollout that creates it; "
                "use --refresh-baseline --base <sha> --head <sha> to shrink it or follow a rename"
            )
            return 1
        BASELINE.write_text(json.dumps(dict(sorted(total.items())), indent=1) + "\n")
        print(f"wrote {len(total)} baseline entries")
        return 0
    if not (a.base and a.head and SHA_RE.fullmatch(a.base) and SHA_RE.fullmatch(a.head)):
        print("::error::--base and --head must be 40-character commit SHAs")
        return 1
    renamed = {n: o for n, o in changed_tests(a.base, a.head).items() if n != o}
    if a.refresh_baseline:
        existing = base_baseline_or_none(git("merge-base", a.base, a.head).strip())
        if existing is None:
            print("::error::the base has no baseline: that is the rollout (--write-baseline)")
            return 1
        if (
            git("rev-parse", "HEAD").strip() != git("rev-parse", f"{a.head}^{{commit}}").strip()
            or git("status", "--porcelain", "--", "tests").strip()
        ):
            print("::error::--refresh-baseline scans the checkout: check out --head first")
            return 1
        new = refreshed(existing, scan_tree(), renamed)
        BASELINE.write_text(json.dumps(new, indent=1) + "\n")
        print(f"refreshed the baseline: {len(existing)} entries, {len(new)} kept")
        return 0
    merge_base = git("merge-base", a.base, a.head).strip()
    base_or_none = base_baseline_or_none(merge_base)
    baseline = base_or_none if base_or_none is not None else tree_counts_at(merge_base)
    paths = changed_tests(a.base, a.head)
    head_baseline = head_baseline_of(a.head)
    errors = check(
        paths,
        added_code(a.base, a.head),
        baseline,
        head_baseline,
        lambda p: read_at(a.head, p),
        (
            lru_cache(maxsize=None)(lambda p: read_at(merge_base, p)),
            lru_cache(maxsize=1)(lambda: head_code(a.head)),
        ),
        head_inits(a.head),
    )
    errors += baseline_growth(base_or_none, head_baseline, renamed)
    print(f"test-quality: {len(paths)} changed test files, {len(errors)} findings")
    for e in errors:
        print(f"::error::{e}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
