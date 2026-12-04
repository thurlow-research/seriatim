"""The `num_ctx` check: the strict parse and the inspection (TD-slice-3 §2.1; SPEC REQ-8, REQ-9).

Pure functions, with no I/O. The check reads a body's keys the way Ollama does, with Go's
`encoding/json` (v1): top-level field names match case-insensitively under Go's folding, and
`options` keys match exactly. A body the check can't read the same way is refused, never
guessed at. Nothing here changes the body: the proxy sends the original bytes (REQ-7).

Standard library only (ADR-001 D7).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol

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


class BadBody(ValueError):
    """→ 400 BAD_REQUEST_BODY."""


class Ambiguous(ValueError):
    """→ 400 NUM_CTX_AMBIGUOUS."""


class Unsupported(ValueError):
    """→ 400 NUM_CTX_UNSUPPORTED_ROUTE."""


class OverLimit(ValueError):
    """→ 422 NUM_CTX_EXCEEDS_LIMIT, with the pattern's `max` as `limit`."""

    limit: int

    def __init__(self, num_ctx: int, model: str, limit: int) -> None:
        super().__init__(f"num_ctx {num_ctx} is over this node's limit for {model}")
        self.limit = limit


class Limits(Protocol):
    """What `inspect` needs of the configured limits: the `max` for a model, or None.

    S3-2 replaces this with the concrete `Limits` of §2.1 (patterns, normal form, overlaps).
    """

    def limit_for(self, model: str) -> int | None: ...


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
