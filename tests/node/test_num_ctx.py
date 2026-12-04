"""`num_ctx.py` (TD-slice-3 §2.1): the strict parse (N1), the inspection (N2), Go's folding (N3)
and the `/v1` rule (N4).

`inspect` takes the configured limits; their real class is S3-2's. Here a small double gives a
`max` per raw model name, and records the names it was asked about.
"""

from __future__ import annotations

import json

import pytest

from seriatim_node.num_ctx import (
    KELVIN,
    LONG_S,
    Ambiguous,
    BadBody,
    OverLimit,
    Parsed,
    Unsupported,
    fold,
    inspect,
    parse_body,
)

DOTLESS_I = "\u0131"  # ı: Go folds it to itself (only the Turkic mappings relate it to i)
DOTTED_I = "\u0130"  # İ: likewise


class FakeLimits:
    """`limit_for` from a fixed table of raw names (S3-2's `Limits` normalises them)."""

    def __init__(self, table: dict[str, int]) -> None:
        self.table = table
        self.asked: list[str] = []

    def limit_for(self, model: str) -> int | None:
        self.asked.append(model)
        return self.table.get(model)


LIMITS = FakeLimits({"qwen2.5:0.5b": 32768})


def body(**fields: object) -> bytes:
    return json.dumps(fields).encode()


def check(raw: bytes, *, v1: bool = False, limits: FakeLimits | None = None) -> None:
    inspect(parse_body(raw), v1=v1, limits=limits)


# --- N1: parse_body ---------------------------------------------------------------------------


@pytest.mark.td("N1")
@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b'{"a":', "the body is not standard JSON"),
        (b"", "the body is not standard JSON"),
        (b"{} {}", "the body is not standard JSON"),
        (b"\xff\xfe", "the body is not UTF-8"),
        (b'{"a":"\xff"}', "the body is not UTF-8"),
        (b"\xef\xbb\xbf{}", "the body is not standard JSON"),  # a UTF-8 BOM
        ('{"model":"m"}'.encode("utf-16"), "the body is not UTF-8"),
        ('{"model":"m"}'.encode("utf-16-le"), "the body is not standard JSON"),
        ('{"model":"m"}'.encode("utf-32"), "the body is not UTF-8"),
        (b"NaN", "the body is not standard JSON"),
        (b'{"a":NaN}', "the body is not standard JSON"),
        (b'{"a":Infinity}', "the body is not standard JSON"),
        (b'{"a":-Infinity}', "the body is not standard JSON"),
        (b'{"a":' + b"1" * 5000 + b"}", "the body is not standard JSON"),  # past 4300 digits
        (b"[1]", "the body is not a JSON object"),
        (b'"x"', "the body is not a JSON object"),
        (b"null", "the body is not a JSON object"),
        (b"1", "the body is not a JSON object"),
        (b"[" * 100_000, "the body is nested too deeply"),
        (b'{"a":' * 100_000, "the body is nested too deeply"),
    ],
)
def test_parse_body_refuses(raw: bytes, message: str) -> None:
    """N1 (REQ-8): anything Go might read differently, or not read as an object, is BadBody."""
    with pytest.raises(BadBody) as info:
        parse_body(raw)
    assert str(info.value) == message


@pytest.mark.td("N1")
def test_parse_body_accepts_and_reads() -> None:
    """N1: `{}`, unusual whitespace, `\\u` escapes and big integers parse; `model` is read."""
    assert parse_body(b"{}") == Parsed(top=(), options=None, model=None)
    spaced = parse_body(b' \t\r\n{ \n"model"\t:\r"qwen2.5:0.5b" ,"n" : 1 }\r\n\t ')
    assert spaced.top == (("model", "qwen2.5:0.5b"), ("n", 1))
    assert spaced.model == "qwen2.5:0.5b"
    escaped = parse_body(b'{"\\u006dodel":"q\\u0077en","\\u006fptions":{"num_ctx":1}}')
    assert escaped.model == "qwen"
    assert escaped.options == (("num_ctx", 1),)
    big = parse_body(b'{"n":123456789012345678901234567890,"m":-1e400,"z":-0}')
    assert big.top == (("n", 123456789012345678901234567890), ("m", float("-inf")), ("z", 0))


@pytest.mark.td("N1")
def test_parse_body_keeps_every_pair_in_order() -> None:
    """N1: duplicates are kept, in order, at the top and in `options`, for `inspect` to see."""
    parsed = parse_body(b'{"b":1,"a":2,"b":3,"options":{"num_ctx":1,"num_ctx":2}}')
    assert [key for key, _ in parsed.top] == ["b", "a", "b", "options"]
    assert parsed.options == (("num_ctx", 1), ("num_ctx", 2))


@pytest.mark.td("N1")
@pytest.mark.parametrize(
    ("raw", "model"),
    [
        (b'{"model":"qwen2.5:0.5b"}', "qwen2.5:0.5b"),
        (b'{"MODEL":"Llama3"}', "Llama3"),  # raw, never normalised
        ('{"modeł":"x","Model":"y"}'.encode(), "y"),
        (b'{"model":""}', None),
        (b'{"model":1}', None),
        (b'{"model":null}', None),
        (b'{"model":["x"]}', None),
        (b'{"model":{"a":"x"}}', None),
        (b'{"model":"x","model":"x"}', None),
        (b'{"model":"x","MODEL":"y"}', None),
        (b'{"models":"x"}', None),
        (b"{}", None),
    ],
)
def test_parse_body_reads_model(raw: bytes, model: str | None) -> None:
    """N1: `model` is the one folded `model` key's value, when it is a non-empty string."""
    assert parse_body(raw).model == model


@pytest.mark.td("N1")
@pytest.mark.parametrize(
    ("raw", "options"),
    [
        (b'{"options":{"num_ctx":8}}', (("num_ctx", 8),)),
        (b'{"OPTIONS":{}}', ()),
        ('{"optionſ":{"a":1}}'.encode(), (("a", 1),)),
        (b'{"options":null}', None),
        (b'{"options":[]}', None),
        (b'{"options":{},"options":{}}', None),
        (b"{}", None),
    ],
)
def test_parse_body_reads_options(raw: bytes, options: object) -> None:
    """N1: `options` holds the pairs of the one folded `options` key, if it is an object."""
    assert parse_body(raw).options == options


# --- N2: inspect ------------------------------------------------------------------------------


@pytest.mark.td("N2")
@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b'{"model":"a","model":"b"}', "the body gives model more than once"),
        (b'{"model":"a","Model":"a"}', "the body gives model more than once"),
        (b'{"options":{},"options":{}}', "the body gives options more than once"),
        (b'{"options":{},"OPTIONS":{"num_ctx":99999}}', "the body gives options more than once"),
        ('{"options":{},"optionſ":{}}'.encode(), "the body gives options more than once"),
        ('{"options":{},"OPTIONſ":{}}'.encode(), "the body gives options more than once"),
        (b'{"num_ctx":1,"NUM_CTX":1}', "the body gives num_ctx more than once"),
        (b'{"stream":true,"stream":false}', "a key is repeated at the top level of the body"),
        (b'{"a":1,"b":1,"a":1}', "a key is repeated at the top level of the body"),
        (b'{"options":{"num_ctx":1,"num_ctx":1}}', "a key is repeated in options"),
        (b'{"options":{"seed":1,"top_k":1,"seed":2}}', "a key is repeated in options"),
        (b'{"options":[]}', "options is not an object"),
        (b'{"options":1}', "options is not an object"),
        (b'{"options":"x"}', "options is not an object"),
        (b'{"options":false}', "options is not an object"),
        (
            b'{"num_ctx":4096,"options":{"num_ctx":4096}}',
            "num_ctx is given both at the top level and in options",
        ),
        (
            b'{"NUM_CTX":1,"options":{"num_ctx":2}}',
            "num_ctx is given both at the top level and in options",
        ),
    ],
)
def test_inspect_ambiguous_keys(raw: bytes, message: str) -> None:
    """N2 (REQ-8; Q5 to Q7): duplicates at the levels read, a bad `options`, both placements."""
    for limits in (None, LIMITS):
        with pytest.raises(Ambiguous) as info:
            check(raw, limits=limits)
        assert str(info.value) == message


@pytest.mark.td("N2")
@pytest.mark.parametrize(
    "value", ["true", "false", "4096.0", "4.096e3", '"4096"', "null", "0", "-1"]
)
@pytest.mark.parametrize("where", ["top", "options"])
def test_inspect_ambiguous_type(value: str, where: str) -> None:
    """N2 (Q8): `num_ctx` must be a JSON integer above 0, in either placement."""
    num_ctx = f'"num_ctx":{value}'
    inner = num_ctx if where == "top" else f'"options":{{{num_ctx}}}'
    raw = ('{"model":"qwen2.5:0.5b",' + inner + "}").encode()
    for limits in (None, LIMITS):
        with pytest.raises(Ambiguous, match="^num_ctx is not a positive integer$"):
            check(raw, limits=limits)


@pytest.mark.td("N2")
@pytest.mark.parametrize(
    "raw",
    [
        b'{"model":"qwen2.5:0.5b","options":{"NUM_CTX":99999}}',  # Ollama ignores it
        b'{"model":"qwen2.5:0.5b","options":{"num_ctx":1,"NUM_CTX":99999}}',
        b'{"model":"qwen2.5:0.5b","options":null}',  # absent, as in Go (Q7)
        b'{"model":"qwen2.5:0.5b","options":null,"num_ctx":1}',
        '{"model":"qwen2.5:0.5b","options":{},"optıons":{"num_ctx":99999}}'.encode(),
        '{"model":"qwen2.5:0.5b","options":{},"optİons":{"num_ctx":99999}}'.encode(),
        '{"model":"qwen2.5:0.5b","options":{"num_ctx":1},"num_ctẋ":99999}'.encode(),
        b'{"model":"qwen2.5:0.5b","a":1,"A":1,"options":{"a":1,"A":1}}',
        b'{"model":"qwen2.5:0.5b","messages":[{"a":1,"a":2}],"options":{"stop":{"a":1,"a":2}}}',
        b'{"model":"qwen2.5:0.5b","options":{"num_ctx":32768}}',  # equal to the limit
        b'{"model":"qwen2.5:0.5b","num_ctx":32768}',
        b'{"model":"qwen2.5:0.5b"}',
        b"{}",
    ],
)
def test_inspect_passes(raw: bytes) -> None:
    """N2: what Go doesn't read as `options` or `num_ctx` is not checked; `null` is absent;
    duplicates below the levels the check reads are not ambiguous (Q6); a value at the limit
    passes."""
    check(raw, limits=LIMITS)
    check(raw)


@pytest.mark.td("N2")
@pytest.mark.parametrize("model", [None, "1", "null", '""', "[]", '{"a":"x"}'])
@pytest.mark.parametrize("num_ctx", ['"num_ctx":40000', '"options":{"num_ctx":1}', '"NUM_CTX":1'])
def test_inspect_needs_model_for_a_limit(model: str | None, num_ctx: str) -> None:
    """N2 (Q9; SPEC §5): with limits and a native `num_ctx`, a missing, non-string or empty
    `model` is BadBody. With no `num_ctx`, or no limits, `model` is not needed."""
    fields = [num_ctx] if model is None else [f'"model":{model}', num_ctx]
    raw = ("{" + ",".join(fields) + "}").encode()
    limits = FakeLimits({"x": 1})
    with pytest.raises(BadBody, match="^the body has no model, which this node's num_ctx limits"):
        check(raw, limits=limits)
    assert limits.asked == []
    check(raw)  # no limits: nothing needs model
    without = ("{" + ",".join(fields[:-1]) + "}").encode()
    check(without, limits=limits)


@pytest.mark.td("N2")
def test_inspect_limit() -> None:
    """N2, steps 6 and 7 (Q9): `limit_for` gets the raw `model`; over its `max` is OverLimit,
    with the `max` as `limit`; at or under it, or for a model with no pattern, the body
    passes."""
    limits = FakeLimits({"Qwen2.5:0.5B": 32768, "tiny:1b": 1})
    with pytest.raises(OverLimit) as info:
        check(b'{"model":"Qwen2.5:0.5B","options":{"num_ctx":32769}}', limits=limits)
    assert info.value.limit == 32768
    assert str(info.value) == "num_ctx 32769 is over this node's limit for Qwen2.5:0.5B"
    assert limits.asked == ["Qwen2.5:0.5B"]
    with pytest.raises(OverLimit) as info:
        check(b'{"MODEL":"tiny:1b","num_ctx":2}', limits=limits)
    assert info.value.limit == 1
    check(b'{"model":"tiny:1b","num_ctx":1}', limits=limits)
    check(b'{"model":"Qwen2.5:0.5B","options":{"num_ctx":32768}}', limits=limits)
    check(b'{"model":"unlimited:7b","options":{"num_ctx":2147483648}}', limits=limits)
    assert limits.asked[-3:] == ["tiny:1b", "Qwen2.5:0.5B", "unlimited:7b"]


@pytest.mark.td("N2")
def test_inspect_order() -> None:
    """N2: the first failing step raises: a duplicate before a bad type, before the model."""
    with pytest.raises(Ambiguous, match="more than once"):
        check(b'{"options":{"num_ctx":"x"},"options":{}}', limits=LIMITS)
    with pytest.raises(Ambiguous, match="repeated in options"):
        check(b'{"options":{"num_ctx":"x","num_ctx":"x"}}', limits=LIMITS)
    with pytest.raises(Ambiguous, match="not an object"):
        check(b'{"options":[],"num_ctx":"x"}', limits=LIMITS)
    with pytest.raises(Ambiguous, match="both at the top level"):
        check(b'{"num_ctx":"x","options":{"num_ctx":"x"}}', limits=LIMITS)
    with pytest.raises(Ambiguous, match="positive integer"):
        check(b'{"num_ctx":0}', limits=LIMITS)


# --- N3: fold ---------------------------------------------------------------------------------


@pytest.mark.td("N3")
def test_fold_runes() -> None:
    """N3: ASCII letters upper-cased, `ſ` → S and `K` → K; `ı` and `İ` unchanged."""
    assert fold("options") == "OPTIONS"
    assert fold("Num_Ctx") == "NUM_CTX"
    assert fold("az09_-AZ{}`@[") == "AZ09_-AZ{}`@["
    assert fold(LONG_S) == "S"
    assert fold(KELVIN) == "K"
    assert fold("optionſ") == "OPTIONS"
    assert fold("OPTIONſ") == "OPTIONS"
    assert fold("\u212aey") == "KEY"
    assert fold(DOTLESS_I) == DOTLESS_I
    assert fold(DOTTED_I) == DOTTED_I
    assert fold("optıons") == "OPT\u0131ONS"
    assert fold("é") == "é"
    assert fold("") == ""


@pytest.mark.td("N3")
def test_fold_reaches_ascii_only_from_ascii_long_s_and_kelvin() -> None:
    """N3: over every code point, `fold(c)` is ASCII only for ASCII, `ſ` and `K`. Folded as one
    string, which `fold` maps one character to one, so the whole range takes well under a
    second."""
    every = "".join(map(chr, range(0x110000)))
    folded = fold(every)
    assert len(folded) == len(every)
    to_ascii = {ord(c) for c, f in zip(every, folded, strict=True) if f.isascii()}
    assert to_ascii == set(range(0x80)) | {ord(LONG_S), ord(KELVIN)}
    changed = {ord(c) for c, f in zip(every, folded, strict=True) if c != f}
    assert changed == set(range(ord("a"), ord("z") + 1)) | {ord(LONG_S), ord(KELVIN)}


@pytest.mark.td("N3")
def test_folded_keys_are_read_as_go_reads_them() -> None:
    """N3: `"optionſ"` is read as `options`; `"optıons"` is not."""
    raw = '{"model":"qwen2.5:0.5b","optionſ":{"num_ctx":40000}}'.encode()
    assert parse_body(raw).options == (("num_ctx", 40000),)
    with pytest.raises(OverLimit):
        check(raw, limits=LIMITS)
    plain = '{"model":"qwen2.5:0.5b","optıons":{"num_ctx":40000}}'.encode()
    assert parse_body(plain).options is None
    check(plain, limits=LIMITS)
    dotted = '{"model":"qwen2.5:0.5b","opt\u0130ons":{"num_ctx":40000}}'.encode()
    assert parse_body(dotted).options is None
    check(dotted, limits=LIMITS)


# --- N4: the /v1 routes -----------------------------------------------------------------------


@pytest.mark.td("N4")
@pytest.mark.parametrize(
    "raw",
    [
        b'{"model":"qwen2.5:0.5b","num_ctx":4096}',
        b'{"model":"qwen2.5:0.5b","options":{"num_ctx":4096}}',
        b'{"model":"qwen2.5:0.5b","NUM_CTX":4096}',
        b'{"model":"qwen2.5:0.5b","OPTIONS":{"num_ctx":4096}}',
        '{"model":"qwen2.5:0.5b","optionſ":{"num_ctx":4096}}'.encode(),
        b'{"num_ctx":1}',  # no model: on /v1 nothing needs it
        b'{"model":"","options":{"num_ctx":1}}',
    ],
)
def test_v1_refuses_num_ctx(raw: bytes) -> None:
    """N4 (REQ-9): on `/v1/*`, any `num_ctx` is Unsupported, with limits or without."""
    for limits in (None, LIMITS):
        with pytest.raises(Unsupported, match="^num_ctx is not supported on the /v1 routes$"):
            check(raw, v1=True, limits=limits)


@pytest.mark.td("N4")
@pytest.mark.parametrize(
    "raw",
    [
        b"{}",  # S1's S17
        b'{"model":"qwen2.5:0.5b","messages":[{"role":"user","content":"hi"}]}',
        b'{"options":null}',
        b'{"model":"qwen2.5:0.5b","options":{"NUM_CTX":99999}}',
    ],
)
def test_v1_passes_without_num_ctx(raw: bytes) -> None:
    """N4: a `/v1` body with no `num_ctx` passes, `model` or not."""
    check(raw, v1=True)
    check(raw, v1=True, limits=LIMITS)


@pytest.mark.td("N4")
@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b'{"num_ctx":1,"num_ctx":1}', Ambiguous),
        (b'{"options":{},"OPTIONS":{"num_ctx":1}}', Ambiguous),
        (b'{"options":"x","num_ctx":1}', Ambiguous),
        (b'{"num_ctx":1,"options":{"num_ctx":1}}', Ambiguous),
        (b'{"num_ctx":"4096"}', Ambiguous),
        (b'{"options":{"num_ctx":0}}', Ambiguous),
    ],
)
def test_v1_strict_rules_come_first(raw: bytes, error: type[Exception]) -> None:
    """N4: on `/v1`, the strict rules come first: a duplicate or a bad value is Ambiguous, not
    Unsupported."""
    for limits in (None, LIMITS):
        with pytest.raises(error):
            check(raw, v1=True, limits=limits)
