"""The `num_ctx` check: the strict parse, the inspection and the limits (TD-slice-3 §2.1; SPEC
REQ-8, REQ-9).

Pure functions, with no I/O. The check reads a body's keys the way Ollama does, with Go's
`encoding/json` (v1): top-level field names match case-insensitively under Go's folding, and
`options` keys match exactly. A body the check can't read the same way is refused, never
guessed at. Nothing here changes the body: the proxy sends the original bytes (REQ-7).

The limits (S3-2) are patterns over model names in Ollama's short form (`normalise_name`),
checked by `Limits` so that no two overlap (`overlaps`) and at most one matches a name.

Standard library only (ADR-001 D7).
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

LONG_S = "ſ"  # ſ: its SimpleFold orbit is S s ſ, so Go folds it to S
KELVIN = "K"  # K (Kelvin sign): its orbit is K k K, so Go folds it to K

# Go's foldName: ASCII letters upper-cased, every other rune to the smallest rune of its
# SimpleFold orbit. Only ſ and K reach ASCII (§2.1); every other non-ASCII rune folds to a
# non-ASCII one, so it can never match an ASCII field name and is left unchanged here.
_FOLD = {c: c - 0x20 for c in range(ord("a"), ord("z") + 1)} | {
    ord(LONG_S): ord("S"),
    ord(KELVIN): ord("K"),
}

MODEL = "MODEL"
OPTIONS = "OPTIONS"
NUM_CTX = "NUM_CTX"
_FIELDS = {MODEL: "model", OPTIONS: "options", NUM_CTX: "num_ctx"}  # folded → as written


def fold(key: str) -> str:
    """Go's folding of a field name, exact for matching `MODEL`, `OPTIONS` and `NUM_CTX`.

    Not `str.upper()`, which maps `ı` to `I`: Go does not fold `ı` or `İ` to ASCII.
    """
    return key.translate(_FOLD)


MODEL_SHOWN_MAX = 256  # the most characters of a request's `model` stored, logged or echoed
CUT = "\u2026"  # …: marks a `model` cut to `MODEL_SHOWN_MAX`
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")  # what `json.loads` keeps of a lone `\ud800`
REPLACEMENT = "\ufffd"  # what Go's decoder, and so Ollama, reads a lone surrogate as


def shown_model(model: str) -> str:
    """`model` as the holder stores it, the log line writes it and the 422 echoes it (TD-slice-3
    §2.3, §2.4, §4): its first `MODEL_SHOWN_MAX` characters (code points, not bytes), then `…`
    when it is longer, with each lone surrogate (a `"\\ud800"` escape, which `json.loads`
    keeps but UTF-8 can't encode) replaced by U+FFFD, as Go's decoder does, so status's UTF-8
    `JSONResponse` can serialize the holder (#209). Only these copies change: matching reads
    the whole value, and the body is sent unchanged (REQ-7)."""
    if len(model) > MODEL_SHOWN_MAX:
        model = model[:MODEL_SHOWN_MAX] + CUT
    return _LONE_SURROGATE.sub(REPLACEMENT, model)


class BadBody(ValueError):
    """→ 400 BAD_REQUEST_BODY."""


class Ambiguous(ValueError):
    """→ 400 NUM_CTX_AMBIGUOUS."""


class Unsupported(ValueError):
    """→ 400 NUM_CTX_UNSUPPORTED_ROUTE."""


class OverLimit(ValueError):
    """→ 422 NUM_CTX_EXCEEDS_LIMIT, with the pattern's `max` as `limit`. The message names
    `model` as `shown_model` gives it, so a long one never makes a long reply."""

    limit: int

    def __init__(self, num_ctx: int, model: str, limit: int) -> None:
        super().__init__(f"num_ctx {num_ctx} is over this node's limit for {shown_model(model)}")
        self.limit = limit


Pairs = tuple[tuple[str, object], ...]


class _Object:
    """A JSON object as its key-value pairs, in order, duplicates kept."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        self.pairs: Pairs = tuple(pairs)


@dataclass(frozen=True, slots=True)
class Parsed:
    """What the strict parse read from a body. Values that are objects are `_Object`s."""

    top: Pairs  # the top-level pairs
    options: Pairs | None  # the pairs of the one `options` value, if it is an object
    model: str | None  # the one `model` value, if it is a non-empty string


def _refuse_constant(name: str) -> object:
    raise ValueError(f"{name} is not standard JSON")


def _only(pairs: Pairs, folded: str) -> object | None:
    """The value of the one top-level key that folds to `folded`, or None for none or more."""
    values = [value for key, value in pairs if fold(key) == folded]
    return values[0] if len(values) == 1 else None


def parse_body(body: bytes) -> Parsed:
    """The strict parse (§2.1). Raises `BadBody` for anything Go might read differently.

    The bytes must be UTF-8 (no BOM, no guessing UTF-16 or UTF-32); `NaN` and the infinities
    are refused; so are numbers past Python's integer-digit limit and nesting that exhausts
    the recursion limit; and the top level must be an object.
    """
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise BadBody("the body is not UTF-8") from None
    try:
        value = json.loads(text, object_pairs_hook=_Object, parse_constant=_refuse_constant)
    except RecursionError:
        raise BadBody("the body is nested too deeply") from None
    except ValueError:  # JSONDecodeError (a BOM included), a constant, or too many digits
        raise BadBody("the body is not standard JSON") from None
    if not isinstance(value, _Object):
        raise BadBody("the body is not a JSON object")
    options = _only(value.pairs, OPTIONS)
    model = _only(value.pairs, MODEL)
    return Parsed(
        top=value.pairs,
        options=options.pairs if isinstance(options, _Object) else None,
        model=model if isinstance(model, str) and model else None,
    )


def _check_duplicates(top: Pairs, options: Pairs | None) -> None:
    exact: set[str] = set()
    named: set[str] = set()
    for key, _ in top:
        folded = fold(key)
        if folded in _FIELDS:
            if folded in named:
                raise Ambiguous(f"the body gives {_FIELDS[folded]} more than once")
            named.add(folded)
        elif key in exact:
            raise Ambiguous("a key is repeated at the top level of the body")
        exact.add(key)
    inner = [key for key, _ in options or ()]
    if len(set(inner)) != len(inner):
        raise Ambiguous("a key is repeated in options")


def inspect(parsed: Parsed, *, v1: bool, limits: Limits | None) -> None:
    """Steps 1 to 7 of §2.1, in order; the first that fails raises. Changes nothing.

    `v1` is true on the `/v1/*` routes. `limits` is None when none are configured.
    """
    _check_duplicates(parsed.top, parsed.options)
    # Step 1 has refused a repeated name, so each folded name is here at most once.
    top = {fold(key): value for key, value in parsed.top if fold(key) in _FIELDS}
    if top.get(OPTIONS) is not None and parsed.options is None:  # null is absent (Q7)
        raise Ambiguous("options is not an object")
    present = [top[NUM_CTX]] if NUM_CTX in top else []
    present += [value for key, value in parsed.options or () if key == "num_ctx"]
    if len(present) > 1:
        raise Ambiguous("num_ctx is given both at the top level and in options")
    if not present:
        return
    num_ctx = present[0]
    if type(num_ctx) is not int or num_ctx <= 0:
        raise Ambiguous("num_ctx is not a positive integer")
    if v1:
        raise Unsupported("num_ctx is not supported on the /v1 routes")
    if limits is None:
        return
    if parsed.model is None:
        raise BadBody("the body has no model, which this node's num_ctx limits need")
    limit = limits.limit_for(parsed.model)
    if limit is not None and num_ctx > limit:
        raise OverLimit(num_ctx, parsed.model, limit)


# --- The limits: names, patterns and the overlap test (§2.1, §2.2) ----------------------------

MAX_PATTERNS = 256  # §2.2
MAX_LIMIT = 2**31 - 1  # Q11: keeps `max` in range for Ollama's integer
PATTERN_FORM = "^[a-z0-9_.:/*-]{1,200}$"  # §2.2, as the messages show it
_PATTERN_RE = re.compile(r"[a-z0-9_.:/*-]{1,200}")  # with fullmatch: `$` would allow a "\n"
_LOWER = {c: c + 0x20 for c in range(ord("A"), ord("Z") + 1)}  # ASCII letters only
REGISTRY = "registry.ollama.ai/"
LIBRARY = "library/"


def _normal(name: str, *, wildcard: bool) -> str:
    """A name, or with `wildcard` a pattern, in Ollama's short form (§2.1, Q1). A pattern whose
    last segment has a `*` gets no `:latest`, since the `*` may match the tag."""
    name = name.translate(_LOWER).removeprefix(REGISTRY).removeprefix(LIBRARY)
    last = name.rpartition("/")[2]
    if ":" not in last and not (wildcard and "*" in last):
        name += ":latest"
    return name


def _in_form(pattern: str) -> bool:
    """Whether `pattern` passes the form check as written: §2.2's characters and length, and
    its own normal form. `library/library/m:1` normalises to `library/m:1`, which does not."""
    return _PATTERN_RE.fullmatch(pattern) is not None and _normal(pattern, wildcard=True) == pattern


def normalise_name(name: str) -> str:
    """A model name in Ollama's short form (§2.1, Q1): ASCII-lower-cased, without a leading
    `registry.ollama.ai/` and then `library/`, and with `:latest` when the last `/`-segment
    has no tag. `Llama3` and `registry.ollama.ai/library/llama3:latest` are `llama3:latest`."""
    return _normal(name, wildcard=False)


@dataclass(frozen=True, slots=True)
class Pattern:
    """One `[[num_ctx_limits]]` table: `text` in normal form, with `*` the only wildcard."""

    text: str
    max: int

    def matches(self, name: str) -> bool:
        """Whether `name`, already normalised, matches. `*` matches any run, `/` included.

        The literal runs between the `*`s are found left to right with `str.find`, which is
        exact for a `*`-only glob and never backtracks, however long a request's `model` is.
        """
        first, *rest = self.text.split("*")
        if not rest:
            return name == first
        *middle, last = rest
        end = len(name) - len(last)
        if end < len(first) or not name.startswith(first) or not name.endswith(last):
            return False
        at = len(first)
        for run in middle:
            found = name.find(run, at, end)
            if found < 0:
                return False
            at = found + len(run)
        return True


State = tuple[int, int]  # a position in each pattern: one state of their product automaton


def _move(pattern: str, at: int, char: str) -> int | None:
    """The state after `char` from position `at`: a `*` loops, a literal must equal `char`."""
    if at < len(pattern):
        if pattern[at] == "*":
            return at
        if pattern[at] == char:
            return at + 1
    return None


def _past_stars(pattern: str, at: int) -> int:
    while at < len(pattern) and pattern[at] == "*":
        at += 1
    return at


def _closure(a: str, b: str, i: int, j: int) -> list[State]:
    """`(i, j)` and every state a `*` can skip to without reading a character."""
    return [
        (x, y) for x in range(i, _past_stars(a, i) + 1) for y in range(j, _past_stars(b, j) + 1)
    ]


def shared_name(a: str, b: str) -> str | None:
    """A shortest name that both patterns match, or None: the breadth-first search of their
    product automaton (§2.1). The alphabet is the literal characters of either pattern: by
    N6's proof a shortest shared name has no other, so "any other character" is never needed.
    """
    alphabet = sorted(set(a + b) - {"*"})
    goal = (len(a), len(b))
    parent: dict[State, tuple[State, str] | None] = {s: None for s in _closure(a, b, 0, 0)}
    queue = deque(parent)
    while queue:
        state = queue.popleft()
        if state == goal:
            chars: list[str] = []
            step = parent[state]
            while step is not None:
                state, char = step
                chars.append(char)
                step = parent[state]
            return "".join(reversed(chars))
        for char in alphabet:
            i, j = _move(a, state[0], char), _move(b, state[1], char)
            if i is None or j is None:
                continue
            for after in _closure(a, b, i, j):
                if after not in parent:
                    parent[after] = (state, char)
                    queue.append(after)
    return None


def overlaps(a: str, b: str) -> bool:
    """Whether some name matches both patterns (REQ-8's deterministic overlap test)."""
    return shared_name(a, b) is not None


class LimitsError(ValueError):
    """Patterns that `Limits` refuses. `where` is `[i].pattern` or `[i].max`, naming one table,
    or empty for the list as a whole, for the configuration to append to its variable."""

    def __init__(self, where: str, message: str) -> None:
        super().__init__(message)
        self.where = where


class Limits:
    """The configured limits (§2.1, §2.2): at most `MAX_PATTERNS` patterns, each in normal
    form, with a `max` from 1 to `MAX_LIMIT`, unique, and no two overlapping. So at most one
    pattern matches a name. Raises `LimitsError` for the first that is not."""

    def __init__(self, patterns: Sequence[Pattern]) -> None:
        if len(patterns) > MAX_PATTERNS:
            raise LimitsError("", f"at most {MAX_PATTERNS} patterns, not {len(patterns)}")
        index: dict[str, int] = {}  # each pattern so far → its position
        for i, pattern in enumerate(patterns):
            text, where = pattern.text, f"[{i}].pattern"
            if not _PATTERN_RE.fullmatch(text.translate(_LOWER)):
                raise LimitsError(where, f"{text!r} does not match {PATTERN_FORM}")
            normal = _normal(text, wildcard=True)
            if normal != text:
                message = f"{text!r} is not in normal form"
                if _in_form(normal):  # suggest only a pattern this check would accept
                    message += f"; write {normal!r}"
                raise LimitsError(where, message)
            if type(pattern.max) is not int or not 1 <= pattern.max <= MAX_LIMIT:
                raise LimitsError(f"[{i}].max", f"must be an integer from 1 to {MAX_LIMIT}")
            if text in index:
                raise LimitsError(where, f"{text!r} is repeated: it is [{index[text]}] too")
            for other, j in index.items():
                shared = shared_name(other, text)
                if shared is not None:
                    raise LimitsError(
                        where, f"{text!r} overlaps [{j}] {other!r}: both match {shared!r}"
                    )
            index[text] = i
        self.patterns: tuple[Pattern, ...] = tuple(patterns)

    def limit_for(self, model: str) -> int | None:
        """The `max` of the one pattern `model` matches once normalised, or None: for no match,
        and for an empty name, which no request's `model` is (`Parsed.model`)."""
        if not model:
            return None
        name = normalise_name(model)
        for pattern in self.patterns:
            if pattern.matches(name):
                return pattern.max
        return None
