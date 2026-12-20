"""Classify the surviving mutants of a mutation run (issue #324).

Report only: nothing here changes the score or the 75 % threshold.  A survivor
is exactly one of:

- ``message-only``: the mutant changes one line, a ``raise``, ``.problem(`` or
  ``log.`` call, and only message text: a string or ``None`` given directly as an
  argument, or the literal pieces of an f-string given directly as one.
- ``platform-unreachable``: the mutated line sits in the body of an ``if`` that
  tests ``sys.platform`` or ``os.name`` for a platform other than this run's.
- ``behavioural``: everything else; the real candidates for a new test.

The rules are conservative: anything they cannot read (a multi-line statement,
a diff of more than one line, source that does not parse) is ``behavioural``.
Standard library only.
"""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter

MESSAGE_ONLY = "message-only"
PLATFORM_UNREACHABLE = "platform-unreachable"
BEHAVIOURAL = "behavioural"
CLASSES = (BEHAVIOURAL, PLATFORM_UNREACHABLE, MESSAGE_ONLY)

_PLATFORM_NAMES = {("sys", "platform"), ("os", "name")}


HUNK_RE = re.compile(r"^@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@")
_NO_NEWLINE = "\\ No newline at end of file"
_FILE_HEADERS = ("--- ", "+++ ", "diff ", "index ")


def changed_lines(diff: str) -> tuple[list[str], list[str], int | None]:
    """The removed lines, the added lines and the old line number of the first removal.

    The hunks are checked against their headers' line counts: a diff that does not add up
    (no header, short or long hunk, stray lines) is unreadable and gives no changed lines,
    so the caller falls back to behavioural.  Content lines are read by the counts, so a
    changed line that looks like a file header (``---1``) stays content.
    """
    old: list[str] = []
    new: list[str] = []
    lineno: int | None = None
    lines = _lines(diff)
    if lines and lines[-1] == "":
        lines.pop()
    i = 0
    seen_hunk = False
    while i < len(lines):
        raw = lines[i]
        m = HUNK_RE.match(raw)
        if m is None:
            if not seen_hunk and raw.startswith(_FILE_HEADERS):
                i += 1
                continue
            return [], [], None
        seen_hunk = True
        cursor = int(m.group(1))
        want_old = 1 if m.group(2) is None else int(m.group(2))
        want_new = 1 if m.group(4) is None else int(m.group(4))
        if (want_old and cursor == 0) or (want_new and int(m.group(3)) == 0):
            return [], [], None  # a non-empty range cannot start at line 0
        i += 1
        got_old = got_new = 0
        while got_old < want_old or got_new < want_new:
            if i >= len(lines):
                return [], [], None
            raw = lines[i]
            i += 1
            tag, text = raw[:1], raw[1:]
            if tag == "-":
                if lineno is None:
                    lineno = cursor + got_old
                old.append(text)
                got_old += 1
            elif tag == "+":
                new.append(text)
                got_new += 1
            elif tag in (" ", ""):
                got_old += 1
                got_new += 1
            elif raw == _NO_NEWLINE:
                continue
            else:
                return [], [], None
        if got_old != want_old or got_new != want_new:
            return [], [], None
        while i < len(lines) and lines[i] == _NO_NEWLINE:
            i += 1
    return old, new, lineno


_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical"}
_LOGGERS = {"log", "logger", "_log", "_logger"}
_EXCEPTION_SUFFIXES = ("Error", "Exception", "Warning")
# Exceptions whose one argument is a value, not a message (``KeyError("slot")`` is the key).
_VALUE_EXCEPTIONS = {"KeyError", "StopIteration", "StopAsyncIteration", "SystemExit"}
# Receivers whose ``.problem(where, what)`` is the capture's; any other ``problem`` is unknown.
_CAPTURES = {"c", "cap", "capture", "self", "err"}


def _last(node: ast.expr) -> str | None:
    """The last name of ``a.b.c`` (``c``) or of a bare name; None for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _message_call(stmt: ast.stmt) -> tuple[ast.Call, str] | None:
    """The call of a one-line ``raise``, ``return`` or bare statement, and its kind.

    The kind is ``raise`` (an exception whose one argument is message text), ``problem``
    (a capture ``.problem(where, what)`` call) or ``log``.  Anything else, a call that
    merely carries those names in a string, a tuple of calls, is not an eligible call.
    """
    if isinstance(stmt, ast.Raise):
        call = stmt.exc
        if isinstance(call, ast.Call):
            name = _last(call.func)
            if (
                name is not None
                and name.endswith(_EXCEPTION_SUFFIXES)
                and name not in _VALUE_EXCEPTIONS
            ):
                return call, "raise"
        return None
    if isinstance(stmt, (ast.Expr, ast.Return)) and isinstance(stmt.value, ast.Call):
        call = stmt.value
        func = call.func
        if not isinstance(func, ast.Attribute):
            return None
        recv = _last(func.value)
        if func.attr == "problem":
            return (call, "problem") if recv in _CAPTURES else None
        if func.attr in _LOG_METHODS and recv in _LOGGERS:
            return call, "log"
    return None


def _blank(node: ast.expr) -> ast.expr | None:
    """The message with its text blanked, or None if it is not message text."""
    if isinstance(node, ast.Constant) and (isinstance(node.value, str) or node.value is None):
        return ast.Constant(value="<message>")
    if isinstance(node, ast.JoinedStr):
        parts = [
            ast.Constant(value="<message>") if isinstance(v, ast.Constant) else v
            for v in node.values
        ]
        return ast.JoinedStr(values=parts)
    return None


def _read(line: str) -> tuple[str, ast.expr | None, bool] | None:
    """For an eligible one-line call: (the AST dump with message text blanked, the message
    expression as written, whether the call formats it with ``%`` arguments); else None.

    Only a string or ``None`` given directly as the message, or the literal pieces of an
    f-string given directly as one, count as message text.  A string inside an expression (a
    subscript key, a call argument, a comparison) stays in the dump, so changing it changes
    the shape.
    """
    try:
        tree = ast.parse(line.strip())
    except (SyntaxError, ValueError):
        return None
    if len(tree.body) != 1:
        return None
    found = _message_call(tree.body[0])
    if found is None:
        return None
    call, kind = found
    # One positional argument is message text, and only for a call whose signature says so:
    # a log call's first, a capture ``.problem(where, what)`` call's ``what`` (a keyword, or
    # the second positional; the location stays), or a raise with that one argument.  Further
    # arguments are values (``%`` substitutions, ``errno``, ``filename``, a structured code).
    if kind == "raise" and (len(call.args) != 1 or call.keywords):
        return None
    args = list(call.args)
    message: ast.expr | None = None
    if kind == "problem":
        keyed = [k for k in call.keywords if k.arg == "what"]
        if keyed:
            blanked = _blank(keyed[0].value)
            if blanked is not None:
                message = keyed[0].value
                keyed[0].value = blanked
        elif len(args) > 1 or (args and any(k.arg == "where" for k in call.keywords)):
            at = 1 if len(args) > 1 else 0
            blanked = _blank(args[at])
            if blanked is not None:
                message = args[at]
                args[at] = blanked
    elif args:
        blanked = _blank(args[0])
        if blanked is not None:
            message = args[0]
            args[0] = blanked
    call.args = args
    formats = kind == "log" and len(args) > 1
    return ast.dump(tree), message, formats


_PLACEHOLDER_RE = re.compile(r"%(?:\([^)]*\))?[-#0 +]*(?:\d+|\*)?(?:\.(?:\d+|\*)?)?[hlL]?[a-zA-Z%]")


def _conversions(message: ast.expr | None) -> list[str] | None:
    """The ``%`` conversions in the message's literal text, in order.

    None when some ``%`` is not part of a conversion this reads (a nested mapping key): the
    template cannot be compared, so the caller abstains.
    """
    texts: list[str] = []
    if isinstance(message, ast.Constant) and isinstance(message.value, str):
        texts = [message.value]
    elif isinstance(message, ast.JoinedStr):
        texts = [
            v.value
            for v in message.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        ]
    found: list[str] = []
    for text in texts:
        got = _PLACEHOLDER_RE.findall(text)
        if text.count("%") != sum(g.count("%") for g in got):
            return None
        found += got
    return found


def _whole_statement(source: str, line: str) -> bool:
    """Is every line of the source that reads ``line`` a statement of its own?

    A line that is only part of a multi-line statement (one element of a parenthesised tuple)
    is not a call statement even when it parses alone.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    want = line.strip()
    hits = [i for i, t in enumerate(_lines(source), 1) if t.strip() == want]
    if not hits:
        return False
    whole = {
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, (ast.Raise, ast.Expr, ast.Return)) and n.end_lineno == n.lineno
    }
    return all(h in whole for h in hits)


def message_only(old: str, new: str, source: str | None = None) -> bool:
    """Only message text differs between two lines of a raise, problem or log call."""
    if old.strip() == new.strip() or _indent(old) != _indent(new):
        return False  # a re-indent can move the statement out of its block
    a, b = _read(old), _read(new)
    if a is None or b is None or a[0] != b[0]:
        return False
    # A changed ``%`` conversion changes how the message formats: that is behaviour.  It only
    # matters when the call passes arguments to format; with none, ``%`` is literal text.
    if a[2]:
        ca, cb = _conversions(a[1]), _conversions(b[1])
        if ca is None or cb is None or ca != cb:
            return False
    # Equal messages mean only something outside the message (a comment) changed.
    if (None if a[1] is None else ast.dump(a[1])) == (None if b[1] is None else ast.dump(b[1])):
        return False
    return source is None or _whole_statement(source, old)


def _platform_test(test: ast.expr) -> tuple[tuple[str, str], str, bool] | None:
    """For ``sys.platform == "win32"`` style tests: (name, constant, negated)."""
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1):
        return None
    left, right = test.left, test.comparators[0]
    if not (
        isinstance(left, ast.Attribute)
        and isinstance(left.value, ast.Name)
        and (left.value.id, left.attr) in _PLATFORM_NAMES
        and isinstance(right, ast.Constant)
        and isinstance(right.value, str)
    ):
        return None
    key = (left.value.id, left.attr)
    if isinstance(test.ops[0], ast.Eq):
        return key, right.value, False
    if isinstance(test.ops[0], ast.NotEq):
        return key, right.value, True
    return None


def _lines(source: str) -> list[str]:
    """Split as the parser counts lines: only ``\\n``, ``\\r\\n`` and ``\\r`` end one."""
    return re.split(r"\r\n|\r|\n", source)


_FAKE_CALLS = {"setattr", "patch", "object", "dict", "setitem", "multiple", "__setattr__"}
_FAKE_PAIRS = _PLATFORM_NAMES


def _targets(node: ast.stmt) -> list[ast.expr]:
    """Every assignment target of the statement, tuples and lists unpacked."""
    if isinstance(node, ast.Assign):
        found = list(node.targets)
    elif isinstance(node, ast.AugAssign) or (isinstance(node, ast.AnnAssign) and node.value):
        found = [node.target]
    else:
        return []
    out: list[ast.expr] = []
    while found:
        t = found.pop()
        if isinstance(t, (ast.Tuple, ast.List)):
            found.extend(t.elts)
        else:
            out.append(t)
    return out


def _faked_in(tree: ast.AST) -> bool:
    """Does the parsed test replace ``sys.platform``, ``os.name`` or the module holding one?

    Conservative: an assignment to any ``.platform``, a ``setattr``/``patch``/``object``/
    ``dict``/``setitem`` call that names the pair, the module (``"sys"``, ``"a.sys"``) or its
    ``__dict__``.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            for t in _targets(node):
                if isinstance(t, ast.Attribute) and (
                    t.attr == "platform" or (t.attr == "name" and isinstance(t.value, ast.Name))
                ):
                    return True
        if not isinstance(node, ast.Call) or _last(node.func) not in _FAKE_CALLS:
            continue
        values = list(node.args) + [k.value for k in node.keywords]
        if any(isinstance(v, ast.Call) and _last(v.func) in {"vars", "globals"} for v in values):
            return True  # a module's namespace passed to a replacing call
        names = {n for v in values for n in [_last(v)] if n}
        texts = {
            v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str)
        }
        for v in values:
            if isinstance(v, ast.JoinedStr | ast.BinOp):
                return True  # a target built at run time cannot be read
            if _last(v) in {"sys", "os"}:
                return True  # the module itself handed to a replacing call
            if _last(node.func) == "patch" and isinstance(v, ast.Name):
                return True  # a target held in a variable
        for text in texts:
            if text in {"platform", "name"}:
                return True  # an attribute key, whatever the module is called here
            if text.rsplit(".", 1)[-1] in {"sys", "os"}:
                return True
            if any(text == f"{a}.{b}" or text.endswith(f".{a}.{b}") for a, b in _FAKE_PAIRS):
                return True
        for v in values:
            if (
                isinstance(v, ast.Attribute)
                and v.attr == "__dict__"
                and _last(v.value) in {"sys", "os"}
            ):
                return True
        if any(a in names | texts and b in texts for a, b in _FAKE_PAIRS):
            return True
    return False


def platform_is_faked(test_sources: list[str]) -> bool:
    """Do the tests set ``sys.platform`` or ``os.name``?  Then a branch can run on any host.

    A test text that does not parse could hide a fake, so it counts as one.
    """
    for text in test_sources:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return True
        if _faked_in(tree):
            return True
    return False


def _rebinds_platform_modules(tree: ast.AST) -> bool:
    """Does the source bind ``sys`` or ``os`` to anything but the plain ``import``?"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            if node.id in {"sys", "os"}:
                return True
        elif isinstance(node, ast.arg) and node.arg in {"sys", "os"}:
            return True
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
            if node.name in {"sys", "os"}:
                return True
        elif isinstance(node, ast.MatchMapping) and node.rest in {"sys", "os"}:
            return True
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for a in node.names:
                bound = a.asname or a.name.split(".")[0]
                plain = (
                    isinstance(node, ast.Import) and a.asname is None and a.name in {"sys", "os"}
                )
                if bound in {"sys", "os"} and not plain:
                    return True
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            if node.name in {"sys", "os"}:
                return True
    return False


def platform_unreachable(source: str, line: str, platform: str = sys.platform) -> bool:
    """Is every line of the source that reads ``line`` in a branch this platform never takes?

    mutmut's hunk numbers count from the start of the mutated function, not the file,
    so the line is found by its text; an ambiguous or missing match is not unreachable.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False
    want = line.strip()
    hits = [i for i, t in enumerate(_lines(source), 1) if t.strip() == want]
    if not want or not hits:
        return False
    if _rebinds_platform_modules(tree) or _faked_in(tree):
        return False  # the source itself replaces the module or sets the attribute
    values = {
        ("sys", "platform"): platform,
        ("os", "name"): "nt" if platform.startswith("win") else "posix",
    }
    dead_spans: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        t = _platform_test(node.test)
        if t is None:
            continue
        key, constant, negated = t
        takes_body = (values[key] == constant) != negated
        dead = node.orelse if takes_body else node.body
        if dead:
            first = min(
                [dead[0].lineno] + [d.lineno for d in getattr(dead[0], "decorator_list", [])]
            )
            if first > node.test.end_lineno:  # not an inline ``if c: stmt``
                dead_spans.append((first, dead[-1].end_lineno or dead[-1].lineno))
    return all(any(lo <= h <= hi for lo, hi in dead_spans) for h in hits)


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def classify(
    diff: str,
    source: str | None = None,
    platform: str = sys.platform,
    test_sources: list[str] | None = None,
) -> str:
    """The class of one survivor, from its unified diff and the file's source.

    ``test_sources`` are the texts of the tests that ran.  If any of them fakes the platform,
    no branch is provably unreachable and the platform class abstains.
    """
    old, new, _ = changed_lines(diff)
    if len(old) != 1 or len(new) != 1:
        return BEHAVIOURAL
    if source is not None:
        try:
            ast.parse(source)
        except (SyntaxError, ValueError):
            return BEHAVIOURAL  # unreadable source: never claim more than behavioural
    if (
        source is not None
        and test_sources is not None  # no test text is no evidence the branch is unreached
        and _indent(old[0]) == _indent(new[0])  # a re-indent can move the line out of the branch
        and not platform_is_faked(test_sources)
        and platform_unreachable(source, old[0], platform)
    ):
        return PLATFORM_UNREACHABLE
    if message_only(old[0], new[0], source):
        return MESSAGE_ONLY
    return BEHAVIOURAL


def summarise(classes: list[str]) -> dict[str, int]:
    """Counts per class, behavioural first, every class present."""
    counts = Counter(classes)
    return {c: counts.get(c, 0) for c in CLASSES}
