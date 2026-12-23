"""The static half of a valid kill (README.md, "A valid kill"). Standard library only.

    screen(test_source, module, module_source, quality_scan) -> [(line, rule), ...]

G1: the test mentions the mutation tool's internals.
G2: the test rebinds a constant or global of the module under test.
The other rules (W1, P1, N1, S1) come from the repo's test-quality screen, passed in as
`quality_scan` so this directory can move without it. A finding is never waived here.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator

Finding = tuple[int, str]

INTERNALS_RE = re.compile(r"MUTANT_UNDER_TEST|mutmut|\bmutants[/\\]|\.meta\b")
_SETTERS = ("setattr", "delattr")


def internals(source: str) -> list[Finding]:
    """G1. The text is searched, comments included; a bare "mutants" string is a path part."""
    lines = {n for n, text in enumerate(source.split("\n"), 1) if INTERNALS_RE.search(text)}
    lines |= {
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and node.value == "mutants"
    }
    return [(n, "G1") for n in sorted(lines)]


def _outer_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Module-level statements, including those under `if`, `try`, `with` and loops."""
    for node in body:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for _, value in ast.iter_fields(node):
            if not isinstance(value, list):
                continue
            yield from _outer_statements([v for v in value if isinstance(v, ast.stmt)])
            for part in value:  # except handlers and match cases hold their own bodies
                if isinstance(part, (ast.excepthandler, ast.match_case)):
                    yield from _outer_statements(part.body)


def module_globals(module_source: str) -> frozenset[str]:
    tree = ast.parse(module_source)
    names: set[str] = set()
    for node in _outer_statements(tree.body):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        for target in targets:
            names |= {
                n.id
                for n in ast.walk(target)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            }
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            names |= set(node.names)
    return frozenset(names)


def _aliases(tree: ast.Module, module: str) -> dict[str, str]:
    """Local name -> the dotted path it was imported as, for names that lead to `module`."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out[a.asname or a.name.split(".")[0]] = (
                    a.name if a.asname else a.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                out[a.asname or a.name] = f"{node.module}.{a.name}"
    return {k: v for k, v in out.items() if f"{module}.".startswith(f"{v}.")}


def _path(node: ast.AST, aliases: dict[str, str]) -> str:
    """The dotted import path an expression names; "" when it isn't an imported name."""
    if isinstance(node, ast.Name):
        return aliases.get(node.id, "")
    if isinstance(node, ast.Attribute):
        head = _path(node.value, aliases)
        return f"{head}.{node.attr}" if head else ""
    return ""


def _is_namespace(node: ast.AST, module: str, aliases: dict[str, str]) -> bool:
    """`module.__dict__` or `vars(module)`."""
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return _path(node.value, aliases) == module
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and len(node.args) == 1
        and _path(node.args[0], aliases) == module
    )


def _text(node: ast.AST | None) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _call_rebinds(call: ast.Call, module: str, names: frozenset[str], al: dict[str, str]) -> bool:
    """setattr, delattr, patch, patch.object, monkeypatch.setitem and patch.dict."""
    func = call.func
    fn = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    kw = {k.arg: k.value for k in call.keywords if k.arg}
    first = call.args[0] if call.args else kw.get("target", kw.get("obj", kw.get("in_dict")))
    second = call.args[1] if len(call.args) > 1 else kw.get("name", kw.get("attribute"))
    if first is None:
        return False
    targets = {f"{module}.{n}" for n in names}
    if fn in ("setitem", "delitem", "dict"):
        dotted = _text(first) == f"{module}.__dict__"
        return dotted or _is_namespace(first, module, al)
    if fn in _SETTERS or fn == "patch":
        if _text(first) in targets:
            return True
    if fn in _SETTERS or fn == "object":
        return _path(first, al) == module and _text(second) in names
    if fn == "multiple":
        owner = _path(first, al) or _text(first)
        return owner == module and bool(names & kw.keys())
    return False


def rebinds(source: str, module: str, module_source: str) -> list[Finding]:
    """G2. Mutating a global object in place is not a rebinding and is left to the hand check."""
    tree = ast.parse(source)
    names = module_globals(module_source)
    al = _aliases(tree, module)
    targets = {f"{module}.{n}" for n in names}
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            if _path(node, al) in targets:
                lines.add(node.lineno)
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            if _is_namespace(node.value, module, al):
                lines.add(node.lineno)
        elif isinstance(node, ast.Call) and _call_rebinds(node, module, names, al):
            lines.add(node.lineno)
    return [(n, "G2") for n in sorted(lines)]


def screen(
    test_source: str,
    module: str,
    module_source: str,
    quality_scan: Callable[[str], list[Finding]],
) -> list[Finding]:
    """Every finding against one test file. An unparseable file raises SyntaxError."""
    found = internals(test_source) + rebinds(test_source, module, module_source)
    return sorted(set(found + quality_scan(test_source)))
