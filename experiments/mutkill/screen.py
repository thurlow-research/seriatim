"""The static half of a valid kill (README.md, "A valid kill"). Standard library only.

    screen(test_source, module, module_source, quality_scan) -> [(line, rule), ...]

G1: the test mentions the mutation tool's internals.
G2: the test rebinds a constant or global of the module under test.
The other rules (W1, P1, N1, S1) come from the repo's test-quality screen, passed in as
`quality_scan` so this directory can move without it. A finding is never waived here.

Static matching cannot close G2 completely; the harness also watches the module's globals.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable

Finding = tuple[int, str]
Aliases = dict[str, set[str]]

INTERNALS_TEXT_RE = re.compile(r"MUTANT_UNDER_TEST|mutmut|\bmutants[/\\]")
INTERNALS_VALUE_RE = re.compile(r"MUTANT_UNDER_TEST|mutmut|(^|[/\\])mutants([/\\]|$)|\.meta\b")
_IMPORTERS = ("importlib.import_module", "__import__")
_MUTATORS = ("update", "__setitem__", "__delitem__", "pop", "setdefault", "clear", "popitem")


def _joined(node: ast.AST) -> str | None:
    """A string or bytes literal, or a `+` of literals, as text; None for anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        value = node.value
        return value.decode("latin-1") if isinstance(value, bytes) else value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _joined(node.left), _joined(node.right)
        return None if left is None or right is None else left + right
    return None


def internals(source: str) -> list[Finding]:
    """G1. The text is searched, comments included, and so is the value of every literal."""
    lines = {n for n, text in enumerate(source.split("\n"), 1) if INTERNALS_TEXT_RE.search(text)}
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.expr):
            continue
        value = _joined(node)
        if value is not None and INTERNALS_VALUE_RE.search(value):
            lines.add(node.lineno)
    return [(n, "G1") for n in sorted(lines)]


def module_globals(module_source: str) -> frozenset[str]:
    """Names the module binds by assignment at its top level, and names under `global`."""
    tree = ast.parse(module_source)
    names: set[str] = set()
    todo: list[ast.AST] = list(tree.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        todo.extend(ast.iter_child_nodes(node))
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            names |= set(node.names)
    return frozenset(names)


def _paths(node: ast.AST, al: Aliases) -> set[str]:
    """The dotted import paths an expression may name; empty when it names none."""
    if isinstance(node, ast.Name):
        return al.get(node.id, set())
    if isinstance(node, ast.Attribute):
        return {f"{head}.{node.attr}" for head in _paths(node.value, al)}
    if isinstance(node, ast.Subscript) and "sys.modules" in _paths(node.value, al):
        key = _joined(node.slice)
        return {key} if key else set()
    if isinstance(node, ast.Call) and node.args:
        named = _paths(node.func, al) | {getattr(node.func, "id", "")}
        key = _joined(node.args[0])
        if key and named.intersection(_IMPORTERS):
            return {key}
    return set()


def _aliases(tree: ast.Module) -> Aliases:
    """Name -> every path it is imported or assigned as, anywhere in the file."""
    al: Aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                al.setdefault(a.asname or top, set()).add(a.name if a.asname else top)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                al.setdefault(a.asname or a.name, set()).add(f"{node.module}.{a.name}")
    assigns = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)]
    for _ in range(3):  # short chains such as `m = mod; n = m`
        for node in assigns:
            found = _paths(node.value, al)
            for target in node.targets:
                if found and isinstance(target, ast.Name):
                    al[target.id] = al.get(target.id, set()) | found
    return al


class _Module:
    """The module under test, as one test file can refer to it."""

    def __init__(self, module: str, names: frozenset[str], al: Aliases) -> None:
        self.module, self.names, self.al = module, names, al
        self.targets = {f"{module}.{n}" for n in names}

    def is_module(self, node: ast.AST) -> bool:
        return self.module in _paths(node, self.al)

    def is_namespace(self, node: ast.AST) -> bool:
        """`module.__dict__`, `vars(module)` or `module.function.__globals__`."""
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            return self.is_module(node.value)
        if isinstance(node, ast.Attribute) and node.attr == "__globals__":
            return any(p.startswith(f"{self.module}.") for p in _paths(node.value, self.al))
        return (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "vars"
            and len(node.args) == 1
            and self.is_module(node.args[0])
        )

    def hits(self, key: ast.AST | None) -> bool:
        """True when a name is one of the globals, or is not a literal and so may be."""
        if key is None:
            return False
        value = _joined(key)
        return value is None or value in self.names

    def rebound_by(self, call: ast.Call) -> bool:
        func = call.func
        attr = func.attr if isinstance(func, ast.Attribute) else ""
        fn = attr or getattr(func, "id", "")
        if any(p.endswith("mock.patch") for p in _paths(func, self.al)):
            fn = "patch"
        kw = {k.arg: k.value for k in call.keywords if k.arg}
        first = call.args[0] if call.args else None
        for name in ("target", "obj", "in_dict", "dic"):
            first = first if first is not None else kw.get(name)
        second = call.args[1] if len(call.args) > 1 else kw.get("name", kw.get("attribute"))
        if isinstance(func, ast.Attribute) and self.is_namespace(func.value):
            if attr == "update":
                unknown = bool(call.args) or any(k.arg is None for k in call.keywords)
                return unknown or bool(self.names & kw.keys())
            return attr in _MUTATORS and (first is None or self.hits(first))
        if isinstance(func, ast.Attribute) and attr in ("__setattr__", "__delattr__"):
            return self.is_module(func.value) and self.hits(first)
        if first is None:
            return False
        if fn in ("setattr", "delattr", "patch") and _joined(first) in self.targets:
            return True
        if fn in ("setattr", "delattr", "object"):
            return self.is_module(first) and self.hits(second)
        if fn in ("setitem", "delitem"):
            key = second if second is not None else kw.get("key")
            return self.is_namespace(first) and self.hits(key)
        if attr == "dict":
            return self.is_namespace(first) or _joined(first) == f"{self.module}.__dict__"
        if fn == "multiple":
            owner = self.is_module(first) or _joined(first) == self.module
            unknown = any(k.arg is None for k in call.keywords)
            return owner and (unknown or bool(self.names & kw.keys()))
        return False


def rebinds(source: str, module: str, module_source: str) -> list[Finding]:
    """G2. Mutating a global object in place is not a rebinding and is left to the hand check."""
    tree = ast.parse(source)
    mod = _Module(module, module_globals(module_source), _aliases(tree))
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            if _paths(node, mod.al) & mod.targets:
                lines.add(node.lineno)
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            if mod.is_namespace(node.value) and mod.hits(node.slice):
                lines.add(node.lineno)
        elif isinstance(node, ast.Call) and mod.rebound_by(node):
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
