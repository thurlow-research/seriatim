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

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")
_PLATFORM_NAMES = {("sys", "platform"), ("os", "name")}


def changed_lines(diff: str) -> tuple[list[str], list[str], int | None]:
    """The removed lines, the added lines and the old line number of the first removal."""
    old: list[str] = []
    new: list[str] = []
    lineno: int | None = None
    cursor: int | None = None
    for raw in _lines(diff):
        m = HUNK_RE.match(raw)
        if m:
            cursor = int(m.group(1))
        elif raw.startswith(("---", "+++")):
            continue
        elif raw.startswith("-"):
            if lineno is None and cursor is not None:
                lineno = cursor
            old.append(raw[1:])
            cursor = None if cursor is None else cursor + 1
        elif raw.startswith("+"):
            new.append(raw[1:])
        elif cursor is not None and raw.startswith(" "):
            cursor += 1
    return old, new, lineno


_CALL_RE = re.compile(
    r"^(?:raise\s+(?!SystemExit\b)[A-Za-z_][\w.]*\("
    r"|(?:self\.)?_?(?:log|logger)\.(?:debug|info|warning|error|exception|critical)\("
    r"|.*\.problem\()"
)
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical", "problem"}


def _is_call_line(first: str) -> bool:
    return _CALL_RE.match(first) is not None


def _message_call(tree: ast.AST) -> tuple[ast.Call, bool] | None:
    """The outermost raise, ``.problem`` or log call of a one-line statement, and is-raise."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            return node.exc, True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _LOG_METHODS
        ):
            return node, False
    return None


def _is_problem(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and call.func.attr == "problem"


def _shape(line: str) -> str | None:
    """The line's AST with message text blanked, or None when it cannot be read.

    Only a string or ``None`` given directly as a positional argument, or the literal
    pieces of an f-string given directly as one, count as message text.  A string inside
    an expression (a subscript key, a call argument, a comparison) stays in the dump, so
    changing it changes the shape.
    """
    try:
        tree = ast.parse(line.strip())
    except (SyntaxError, ValueError):
        return None
    found = _message_call(tree)
    if found is None:
        return None
    call, is_raise = found
    # One positional argument is message text, and only for a call whose signature says so:
    # a log call's first, a capture ``.problem(where, what)`` call's second (its first is a
    # location, which stays), or a raise with that one argument, qualified or not.  Further
    # arguments are values (``%`` substitutions, ``errno``, ``filename``, a structured code).
    if not call.args or (is_raise and len(call.args) > 1):
        return None
    args: list[ast.expr] = list(call.args)
    at = 1 if _is_problem(call) and len(args) > 1 else 0
    first = args[at]
    if isinstance(first, ast.Constant) and (isinstance(first.value, str) or first.value is None):
        args[at] = ast.Constant(value="<message>")
    elif isinstance(first, ast.JoinedStr):
        parts = [
            ast.Constant(value="<message>") if isinstance(v, ast.Constant) else v
            for v in first.values
        ]
        args[at] = ast.JoinedStr(values=parts)
    call.args = args
    return ast.dump(tree)


_PLACEHOLDER_RE = re.compile(r"%(?:\([^)]*\))?[-#0 +]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[a-zA-Z%]")


def _placeholders(line: str) -> list[str] | None:
    """The ``%`` conversions in the line's string literals, in order, or None if unreadable."""
    try:
        tree = ast.parse(line.strip())
    except (SyntaxError, ValueError):
        return None
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += _PLACEHOLDER_RE.findall(node.value)
    return found


def message_only(old: str, new: str) -> bool:
    """Only message text differs between two lines of a raise, problem or log call."""
    if not _is_call_line(old.strip()) or not _is_call_line(new.strip()):
        return False
    if old.strip() == new.strip():
        return False
    a, b = _shape(old), _shape(new)
    if a is None or a != b:
        return False
    # A changed ``%`` conversion changes how the message formats: that is behaviour.
    return _placeholders(old) == _placeholders(new)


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


_FAKE_RE = re.compile(
    r"""(?:setattr|patch|object|dict)\b[\s\S]{0,300}?"""
    r"""(?:sys\.platform|os\.name|\bsys\b\s*,\s*["']platform["']|\bos\b\s*,\s*["']name["'])"""
    r"|(?:sys\.platform|os\.name)\s*=(?!=)"
)


def platform_is_faked(test_sources: list[str]) -> bool:
    """Do the tests set ``sys.platform`` or ``os.name``?  Then a branch can run on any host."""
    return any(_FAKE_RE.search(t) for t in test_sources)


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
        if dead and dead[0].lineno > node.test.end_lineno:  # not an inline ``if c: stmt``
            dead_spans.append((dead[0].lineno, dead[-1].end_lineno or dead[-1].lineno))
    return all(any(lo <= h <= hi for lo, hi in dead_spans) for h in hits)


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
        and not platform_is_faked(test_sources)
        and platform_unreachable(source, old[0], platform)
    ):
        return PLATFORM_UNREACHABLE
    if message_only(old[0], new[0]):
        return MESSAGE_ONLY
    return BEHAVIOURAL


def summarise(classes: list[str]) -> dict[str, int]:
    """Counts per class, behavioural first, every class present."""
    counts = Counter(classes)
    return {c: counts.get(c, 0) for c in CLASSES}
