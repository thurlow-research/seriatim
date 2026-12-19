"""Classify the surviving mutants of a mutation run (SPEC REQ-61, issue #324).

Report only: nothing here changes the score or the 75 % threshold.  A survivor
is exactly one of:

- ``message-only``: the mutant changes one line, a ``raise``, ``.problem(`` or
  ``log.`` call, and only its message (string literals, ``None`` or a dropped
  argument).  The suite deliberately never asserts wording.
- ``platform-unreachable``: the mutated line sits in the body of an ``if`` that
  tests ``sys.platform`` or ``os.name`` for a platform other than this run's.
- ``behavioural``: everything else; the real candidates for a new test.

The rules are conservative: anything they cannot read (a multi-line statement,
a diff of more than one line, source that does not parse) is ``behavioural``.
Standard library only.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from collections import Counter

MESSAGE_ONLY = "message-only"
PLATFORM_UNREACHABLE = "platform-unreachable"
BEHAVIOURAL = "behavioural"
CLASSES = (BEHAVIOURAL, PLATFORM_UNREACHABLE, MESSAGE_ONLY)

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")
_STRING_TYPES = {tokenize.STRING} | {
    getattr(tokenize, n)
    for n in ("FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END")
    if hasattr(tokenize, n)
}
_PLATFORM_NAMES = {("sys", "platform"), ("os", "name")}
_WINDOWS_VALUES = {"win32", "nt", "cygwin"}


def changed_lines(diff: str) -> tuple[list[str], list[str], int | None]:
    """The removed lines, the added lines and the old line number of the first removal."""
    old: list[str] = []
    new: list[str] = []
    lineno: int | None = None
    cursor: int | None = None
    for raw in diff.splitlines():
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


def _tokens(line: str) -> list[tokenize.TokenInfo] | None:
    out: list[tokenize.TokenInfo] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(line.strip() + "\n").readline):
            if tok.type not in (tokenize.NEWLINE, tokenize.NL, tokenize.ENDMARKER):
                out.append(tok)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    return out


def _is_call_line(first: str) -> bool:
    head = first.split("(")[0]
    return (
        first.startswith("raise ")
        or ".problem(" in first
        or first.startswith("log.")
        or "log." in head
    )


def message_only(old: str, new: str) -> bool:
    """Only message text differs between two lines of a raise, problem or log call."""
    first = old.strip()
    if not _is_call_line(first):
        return False
    # the callee (and so an exception's type) must be untouched
    if first.split("(")[0] != new.strip().split("(")[0]:
        return False
    a, b = _tokens(old), _tokens(new)
    if a is None or b is None:
        return False
    ca = Counter((t.type, t.string) for t in a)
    cb = Counter((t.type, t.string) for t in b)
    removed, added = list((ca - cb).elements()), list((cb - ca).elements())
    diff = removed + added
    if not diff:
        return False
    for kind, text in diff:
        if (
            kind in _STRING_TYPES
            or kind == tokenize.OP
            or (kind == tokenize.NAME and text == "None")
        ):
            continue
        return False  # a name, number or other token changed: behaviour
    if ("None" in (t for k, t in added if k == tokenize.NAME)) and not any(
        k in _STRING_TYPES for k, _ in removed
    ):
        return False  # None replaced something that was not a message
    return any(kind != tokenize.OP for kind, _ in diff)


def _platform_test(test: ast.expr) -> tuple[bool, bool] | None:
    """For ``sys.platform == "win32"`` style tests: (is_windows_value, negated)."""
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
    if isinstance(test.ops[0], ast.Eq):
        return right.value in _WINDOWS_VALUES, False
    if isinstance(test.ops[0], ast.NotEq):
        return right.value in _WINDOWS_VALUES, True
    return None


def platform_unreachable(source: str, lineno: int, platform: str = sys.platform) -> bool:
    """Is the line in a branch this platform never takes (a ``win32`` branch on Linux)?"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    here_windows = platform.startswith("win")
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        t = _platform_test(node.test)
        if t is None:
            continue
        windows_value, negated = t
        # the branch the test selects when this platform is what it is
        takes_body = (windows_value == here_windows) != negated
        dead = node.orelse if takes_body else node.body
        if dead and dead[0].lineno <= lineno <= (dead[-1].end_lineno or dead[-1].lineno):
            return True
    return False


def classify(diff: str, source: str | None = None, platform: str = sys.platform) -> str:
    """The class of one survivor, from its unified diff and the file's source."""
    old, new, lineno = changed_lines(diff)
    if len(old) != 1 or len(new) != 1:
        return BEHAVIOURAL
    if source is not None and lineno is not None and platform_unreachable(source, lineno, platform):
        return PLATFORM_UNREACHABLE
    if message_only(old[0], new[0]):
        return MESSAGE_ONLY
    return BEHAVIOURAL


def summarise(classes: list[str]) -> dict[str, int]:
    """Counts per class, behavioural first, every class present."""
    counts = Counter(classes)
    return {c: counts.get(c, 0) for c in CLASSES}
