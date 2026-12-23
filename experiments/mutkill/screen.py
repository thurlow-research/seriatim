"""The static half of a valid kill (README.md, "A valid kill"). Standard library only.

    screen(test_source, module, module_source, quality_scan, source_of) -> [(line, rule), ...]

G1: the test mentions the mutation tool's internals.
G2: the test rebinds a constant or global of the module under test.
The other rules (W1, P1, N1, S1) come from the repo's test-quality screen, passed in as
`quality_scan` so this directory can move without it. A finding is never waived here.

`source_of` maps a dotted module name to its source, or None when it can't be read. It tells an
imported function, class or module from imported data. It answers for `<package>.__init__` when the
name is a package.

Static matching cannot close G2 completely; the harness also checks the module's bindings. A patch
API is known by its receiver, so one reached another way (`getfixturevalue`, an instance attribute,
a renamed `mocker`, a walrus) is the harness's to catch. G1 sees only text that is written out: a
name computed at run time (a variable, `join`, `format`) is missed.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Callable, Iterator

Finding = tuple[int, str]
Aliases = dict[str, set[str]]
SourceOf = Callable[[str], "str | None"]

INTERNALS_TEXT_RE = re.compile(r"MUTANT_UNDER_TEST|mutmut|\bmutants[/\\]")
META_COMMENT_RE = re.compile(r"\.meta\b")
INTERNALS_VALUE_RE = re.compile(r"MUTANT_UNDER_TEST|mutmut|(^|[/\\])mutants([/\\]|$)|\.meta\b")
_IMPORTERS = ("importlib.import_module", "__import__")
_MUTATORS = ("update", "__setitem__", "__delitem__", "pop", "setdefault", "clear", "popitem")
_MOCKERS = {"mocker", "class_mocker", "module_mocker", "package_mocker", "session_mocker"}
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
# `patch.multiple`'s own parameters, which it never patches.
_MULTIPLE_OPTIONS = {"target", "spec", "create", "spec_set", "autospec", "new_callable"}
_LITERALS = (
    ast.Constant,
    ast.Tuple,
    ast.List,
    ast.Set,
    ast.Dict,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.BinOp,
    ast.UnaryOp,
    ast.JoinedStr,
)


def _joined(node: ast.AST) -> str | None:
    """Text written out as literals: a string or bytes, a `+` of them, or an f-string of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        value = node.value
        return value.decode("latin-1") if isinstance(value, bytes) else value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _joined(node.left), _joined(node.right)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.JoinedStr):
        parts = [_formatted(v) for v in node.values]
        return None if None in parts else "".join(p for p in parts if p is not None)
    return None


def _formatted(node: ast.AST) -> str | None:
    """One part of an f-string, when formatting it cannot change its text."""
    if isinstance(node, ast.FormattedValue):
        inner = node.value
        plain = node.format_spec is None and node.conversion in (-1, ord("s"))
        is_bytes = isinstance(inner, ast.Constant) and isinstance(inner.value, bytes)
        return _joined(inner) if plain and not is_bytes else None
    return _joined(node)


def _names_internals(node: ast.AST) -> bool:
    value = _joined(node) if isinstance(node, ast.expr) else None
    return value is not None and bool(INTERNALS_VALUE_RE.search(value))


def internals(source: str) -> list[Finding]:
    """G1. The text is searched, comments included, and so is the value of every literal."""
    written = {n for n, text in enumerate(source.split("\n"), 1) if INTERNALS_TEXT_RE.search(text)}
    lines = set(written)
    tree = ast.parse(source)
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT and META_COMMENT_RE.search(token.string):
            lines.add(token.start[0])
    for node in ast.walk(tree):
        if _names_internals(node) and not any(
            _names_internals(n) for n in ast.walk(node) if n is not node
        ):  # the innermost expression only
            assert isinstance(node, ast.expr)
            # A literal over several lines is reported where the text search found the word.
            if written.isdisjoint(range(node.lineno, (node.end_lineno or node.lineno) + 1)):
                lines.add(node.lineno)
    return [(n, "G1") for n in sorted(lines)]


def _top_level(tree: ast.Module) -> Iterator[ast.AST]:
    """Nodes that run in module scope. A def or class is yielded without its body, but with the
    defaults, decorators and bases that run where it is defined."""
    todo: list[ast.AST] = list(tree.body)
    while todo:
        node = todo.pop()
        yield node
        if isinstance(node, (*_DEFS, ast.Lambda)):
            todo.extend(_enclosing(node))
            continue
        if isinstance(node, ast.comprehension):
            # The target is local to the comprehension; a walrus elsewhere in it is not.
            todo.extend([node.iter, *node.ifs])
            continue
        todo.extend(ast.iter_child_nodes(node))


def _enclosing(node: ast.AST) -> list[ast.expr]:
    """The parts of a def, class or lambda that run in the scope around it."""
    if isinstance(node, ast.ClassDef):
        return [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return []
    decorators = [] if isinstance(node, ast.Lambda) else node.decorator_list
    defaults = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
    return [*decorators, *defaults]


def _bound_names(node: ast.AST) -> list[str]:
    """The names this node assigns (imports, defs and classes aside)."""
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
        return [node.id]
    if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
        return [node.name]
    if isinstance(node, ast.MatchMapping) and node.rest:
        return [node.rest]
    return []


def _base(node: ast.ImportFrom, module: str, source_of: SourceOf | None) -> str:
    """The absolute module an `from ... import` reads."""
    if not node.level:
        return node.module or ""
    if source_of is not None and source_of(f"{module}.__init__") is not None:
        module = f"{module}.__init__"  # a package counts its own name as a level
    parts = module.split(".")[: -node.level]
    return ".".join([*parts, node.module] if node.module else parts)


def _source(name: str, source_of: SourceOf) -> str | None:
    """A module's source; a package answers under `<package>.__init__`."""
    source = source_of(f"{name}.__init__")
    return source_of(name) if source is None else source


def _is_data(base: str, name: str, source_of: SourceOf | None, depth: int = 0) -> bool:
    """Is `from base import name` data, not a function, class or module?

    What `base` itself binds wins over a submodule of the same name. A lower-case name that any
    binding makes code may be code, whatever the order. When neither can be read, an all-capitals
    name is data.
    """
    if source_of is None or depth > 5:
        return name.isupper()
    found: list[bool] = []  # one answer for each binding of `name`
    for node in _top_level(ast.parse(_source(base, source_of) or "")):
        if isinstance(node, _DEFS) and node.name == name:
            found.append(False)
        if isinstance(node, ast.Import):
            if any((a.asname or a.name.split(".")[0]) == name for a in node.names):
                found.append(False)
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if (a.asname or a.name) == name:
                    origin = _base(node, base, source_of)
                    if (origin, a.name) != (base, name):  # `from . import sub` is the submodule
                        found.append(_is_data(origin, a.name, source_of, depth + 1))
        for target, value in _assignments(node):
            if isinstance(target, ast.Name) and target.id == name:
                # `run = _inst.run` may be a function, so only a written-out value is data.
                found.append(name.isupper() or isinstance(value, _LITERALS))
    if found:
        return found[0] if name.isupper() else all(found)
    if _source(f"{base}.{name}", source_of) is not None:
        return False
    return name.isupper()


def _undecided(node: ast.AST) -> set[int]:
    """Name targets that may hold a function or nothing, which the harness judges instead:
    `run = math.sin`, `run = make()`, a bare `run: object`, a walrus in a generator expression."""
    if isinstance(node, ast.AnnAssign) and node.value is None:
        return {id(node.target)}  # binds nothing
    if isinstance(node, ast.GeneratorExp):  # it may never be consumed
        return {
            id(n.target)
            for n in ast.walk(node)
            if isinstance(n, ast.NamedExpr) and not n.target.id.isupper()
        }
    if isinstance(node, ast.NamedExpr):
        written = isinstance(node.value, _LITERALS) or node.target.id.isupper()
        return set() if written else {id(node.target)}
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return set()
    return {
        id(target)
        for target, value in _assignments(node)
        if isinstance(target, ast.Name)
        and not target.id.isupper()
        and not isinstance(value, _LITERALS)
    }


def module_globals(
    module_source: str, module: str = "", source_of: SourceOf | None = None
) -> frozenset[str]:
    """Names the module binds as data at its top level, imports of data included, and `global`s.

    A lower-case name that a top-level `def`, `class` or import of code also binds is left to
    the harness.
    """
    tree = ast.parse(module_source)
    names: set[str] = set()
    skipped: set[int] = set()
    defined: set[str] = set()
    for node in _top_level(tree):  # an assignment is yielded before its targets
        if isinstance(node, _DEFS) and not node.name.isupper():
            defined.add(node.name)
        skipped |= _undecided(node)
        if id(node) not in skipped:
            names.update(_bound_names(node))
        if isinstance(node, ast.Import):
            bound_modules = [a.asname or a.name.split(".")[0] for a in node.names]
            defined.update(b for b in bound_modules if not b.isupper())
        if isinstance(node, ast.ImportFrom):
            base = _base(node, module, source_of)
            for a in node.names:
                bound = a.asname or a.name
                if a.name != "*" and _is_data(base, a.name, source_of):
                    names.add(bound)
                elif not bound.isupper():
                    defined.add(bound)
    names -= defined
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            names |= set(node.names)
    return frozenset(names)


def _argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _imported(call: ast.Call, al: Aliases) -> set[str]:
    """What a call that looks a module up returns, as dotted paths."""
    func = call.func
    named = _paths(func, al) | {getattr(func, "id", "")}
    name = _argument(call, 0, "name")
    key = _joined(name) if name is not None else None
    if isinstance(func, ast.Attribute) and func.attr == "get":
        if "sys.modules" in _paths(func.value, al):
            first = _joined(call.args[0]) if call.args else None
            return {first} if first else set()
    if not key or not named.intersection(_IMPORTERS):
        return set()
    if "__import__" not in named:
        return {key}
    # `__import__("a.b")` returns `a`, unless `fromlist` is not empty.
    top = key.split(".")[0]
    fromlist = _argument(call, 3, "fromlist")
    if fromlist is None or (isinstance(fromlist, ast.Constant) and not fromlist.value):
        return {top}
    if isinstance(fromlist, (ast.List, ast.Tuple)):
        return {key} if fromlist.elts else {top}
    return {top, key}


def _paths(node: ast.AST, al: Aliases) -> set[str]:
    """The dotted import paths an expression may name; empty when it names none."""
    if isinstance(node, ast.Name):
        return al.get(node.id, set())
    if isinstance(node, ast.Attribute):
        return {f"{head}.{node.attr}" for head in _paths(node.value, al)}
    if isinstance(node, ast.NamedExpr):
        return _paths(node.value, al)
    if isinstance(node, ast.Subscript) and "sys.modules" in _paths(node.value, al):
        key = _joined(node.slice)
        return {key} if key else set()
    if isinstance(node, ast.Call):
        return _imported(node, al)
    return set()


def _names(target: ast.expr) -> Iterator[ast.Name]:
    """The plain names a target stores, however deeply it is unpacked."""
    if isinstance(target, ast.Name):
        yield target
    elif isinstance(target, ast.Starred):
        yield from _names(target.value)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            yield from _names(element)


def _pairs(target: ast.expr, value: ast.expr) -> list[tuple[ast.expr, ast.expr]]:
    """(target, value) for each store. A part whose value can't be told gets the whole value."""
    if isinstance(target, ast.Starred):
        return [(name, value) for name in _names(target)]
    if not isinstance(target, (ast.Tuple, ast.List)):
        return [(target, value)]
    targets = target.elts
    values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else []
    if not values or any(isinstance(v, ast.Starred) for v in values):
        return [(name, value) for name in _names(target)]
    stars = [i for i, t in enumerate(targets) if isinstance(t, ast.Starred)]
    head = stars[0] if stars else len(targets)
    tail = len(targets) - head - 1 if stars else 0
    pairs = [p for t, v in zip(targets[:head], values, strict=False) for p in _pairs(t, v)]
    if stars:
        pairs += [(name, value) for name in _names(targets[head])]
    if tail:
        for t, v in zip(targets[-tail:], values[-tail:], strict=False):
            pairs += _pairs(t, v)
    return pairs


def _pair_keys(node: ast.expr) -> list[str | None]:
    """The keys a written-out argument to `update` sets; None for one that can't be read."""
    if isinstance(node, ast.Dict):
        return [_joined(k) if k else None for k in node.keys]
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [None]
    return [
        _joined(pair.elts[0]) if isinstance(pair, (ast.Tuple, ast.List)) and pair.elts else None
        for pair in node.elts
    ]


def _assignments(node: ast.AST) -> list[tuple[ast.expr, ast.expr]]:
    """(target, value) for each assignment this node makes, loops and unpacking included."""
    if isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
        return [(node.target, node.value)] if node.value is not None else []
    if isinstance(node, (ast.For, ast.AsyncFor)):
        return [(name, node.iter) for name in _names(node.target)]
    if not isinstance(node, ast.Assign):
        return []
    return [pair for target in node.targets for pair in _pairs(target, node.value)]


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
    assigns = [pair for n in ast.walk(tree) for pair in _assignments(n)]
    for _ in range(3):  # short chains such as `m = mod; n = m`
        for target, value in assigns:
            found = _paths(value, al)
            if found and isinstance(target, ast.Name):
                al[target.id] = al.get(target.id, set()) | found
    return al


class _Module:
    """The module under test, as one test file can refer to it."""

    def __init__(
        self, module: str, names: frozenset[str], defs: frozenset[str], al: Aliases
    ) -> None:
        self.module, self.names, self.defs, self.al = module, names, defs, al
        self.targets = {f"{module}.{n}" for n in names}
        self.patches = {"patch"}
        self.monkeys = {"monkeypatch"}

    def is_module(self, node: ast.AST) -> bool:
        return self.module in _paths(node, self.al)

    def owns(self, path: str) -> bool:
        """Is this a function or method defined in the module, not one of a submodule?"""
        head, _, rest = path.partition(f"{self.module}.")
        return not head and rest.split(".")[0] in self.defs

    def is_namespace(self, node: ast.AST) -> bool:
        """`module.__dict__`, `vars(module)` or `module.function.__globals__`."""
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            return self.is_module(node.value)
        if isinstance(node, ast.Attribute) and node.attr == "__globals__":
            return any(self.owns(p) for p in _paths(node.value, self.al))
        return (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "vars"
            and len(node.args) == 1
            and self.is_module(node.args[0])
        )

    def hits(self, key: ast.AST | None) -> bool:
        """True when a name is one of the globals, or is not a literal and so may be one."""
        if key is None:
            return False
        value = _joined(key)
        return bool(self.names) if value is None else value in self.names

    def updates(self, call: ast.Call) -> bool:
        """Does `namespace.update(...)` set a global, or keys that can't be read?"""
        keys = {k.arg for k in call.keywords if k.arg}
        unknown = any(k.arg is None for k in call.keywords)
        for arg in call.args:
            found = _pair_keys(arg)
            unknown = unknown or None in found
            keys |= {k for k in found if k is not None}
        return bool(self.names) and (unknown or bool(self.names & keys))

    def is_patch(self, node: ast.AST) -> bool:
        """`patch` or `mocker.patch`: the receiver of `.object`, `.dict` and `.multiple`."""
        if any(p.endswith("mock.patch") for p in _paths(node, self.al)):
            return True
        if isinstance(node, ast.Attribute):  # not some other object's `patch`
            owner = node.value
            name = owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")
            return node.attr == "patch" and name in _MOCKERS
        return getattr(node, "id", "") in self.patches

    def is_monkeypatch(self, node: ast.AST) -> bool:
        """The fixture, a `MonkeyPatch` or a name bound to either."""
        if isinstance(node, ast.Name):
            return node.id in self.monkeys
        if isinstance(node, ast.Attribute):
            return node.attr == "monkeypatch"
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "context":
            return self.is_monkeypatch(func.value) or self.is_monkeypatch_class(func.value)
        return self.is_monkeypatch_class(func)

    def is_monkeypatch_class(self, node: ast.AST) -> bool:
        return any(p.endswith(".MonkeyPatch") for p in _paths(node, self.al))

    def is_patch_call(self, func: ast.expr) -> bool:
        """A builtin or a patch API, not an unrelated object's method of the same name."""
        if not isinstance(func, ast.Attribute):
            return True
        if func.attr == "patch":
            return self.is_patch(func)
        if func.attr == "object":
            return self.is_patch(func.value)
        return self.is_monkeypatch(func.value) or "builtins" in _paths(func.value, self.al)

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
                return self.updates(call)
            if first is None:  # `clear`, `popitem`
                return attr in _MUTATORS and bool(self.names)
            return attr in _MUTATORS and self.hits(first)
        if isinstance(func, ast.Attribute) and attr in ("__setattr__", "__delattr__"):
            return self.is_module(func.value) and self.hits(first)
        if first is None:
            return False
        if "importlib.reload" in _paths(func, self.al):
            return self.is_module(first)  # a reload rebinds every global
        api = self.is_patch_call(func)
        if api and fn in ("setattr", "delattr", "patch") and _joined(first) in self.targets:
            return True
        of_patch = isinstance(func, ast.Attribute) and self.is_patch(func.value)
        if (api and fn in ("setattr", "delattr")) or (fn == "object" and of_patch):
            return self.is_module(first) and self.hits(second)
        if api and fn in ("setitem", "delitem"):
            key = second if second is not None else kw.get("key")
            return self.is_namespace(first) and self.hits(key)
        if attr == "dict" and of_patch:
            named = self.is_namespace(first) or _joined(first) == f"{self.module}.__dict__"
            return named and bool(self.names)
        if fn == "multiple" and of_patch:
            owner = self.is_module(first) or _joined(first) == self.module
            unknown = any(k.arg is None for k in call.keywords)
            patched = kw.keys() - _MULTIPLE_OPTIONS
            return owner and bool(self.names) and (unknown or bool(self.names & patched))
        return False


def rebinds(
    source: str, module: str, module_source: str, source_of: SourceOf | None = None
) -> list[Finding]:
    """G2. Mutating a global object in place is not a rebinding and is left to the hand check."""
    tree = ast.parse(source)
    defs = frozenset(n.name for n in _top_level(ast.parse(module_source)) if isinstance(n, _DEFS))
    names = module_globals(module_source, module, source_of)
    mod = _Module(module, names, defs, _aliases(tree))
    for node in ast.walk(tree):  # `p = mocker.patch`
        for target, value in _assignments(node):
            if isinstance(target, ast.Name) and mod.is_patch(value):
                mod.patches.add(target.id)
    nodes = list(ast.walk(tree))
    for _ in range(3):  # `with monkeypatch.context() as m`, `mp = pytest.MonkeyPatch()`
        for node in nodes:
            bound = _assignments(node)
            if isinstance(node, ast.withitem) and node.optional_vars is not None:
                bound = [(node.optional_vars, node.context_expr)]
            for target, value in bound:
                if isinstance(target, ast.Name) and mod.is_monkeypatch(value):
                    mod.monkeys.add(target.id)
            if isinstance(node, ast.arg) and node.annotation is not None:
                if mod.is_monkeypatch_class(node.annotation):
                    mod.monkeys.add(node.arg)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):  # a fixture that
                if any(  # hands one on, under its own name
                    isinstance(n, (ast.Yield, ast.Return))
                    and n.value is not None
                    and mod.is_monkeypatch(n.value)
                    for n in ast.walk(node)
                ):
                    mod.monkeys.add(node.name)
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
    source_of: SourceOf | None = None,
) -> list[Finding]:
    """Every finding against one test file. An unparseable file raises SyntaxError."""
    found = internals(test_source) + rebinds(test_source, module, module_source, source_of)
    return sorted(set(found + quality_scan(test_source)))
