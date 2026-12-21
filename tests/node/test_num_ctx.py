"""`num_ctx.py` (TD-slice-3 §2.1): the strict parse (N1), the inspection (N2), Go's folding (N3)
and the `/v1` rule (N4); the limits in the configuration (N5, §2.2), the overlap test (N6), and
the names and `limit_for` (N7). Last, `main()` serving with limits configured, now that S3-3
has removed S3-2's guard (no TD ID).

N1 to N4 give `inspect` a small double for the limits, with a `max` per raw model name, that
records the names it was asked about; N7 checks the real `Limits` with `inspect` too.
"""

from __future__ import annotations

import itertools
import logging
import os
import re

import pytest
from harness import key_tables, limit_tables
from hypothesis import given, settings
from hypothesis import strategies as st

from seriatim_node import app
from seriatim_node.auth import new_key
from seriatim_node.config import (
    ALLOW_WARNING,
    LIMITS_VAR,
    NO_KEYS,
    ConfigError,
    NumCtxLimit,
    load_settings,
)
from seriatim_node.num_ctx import (
    KELVIN,
    LONG_S,
    MAX_LIMIT,
    MODEL_SHOWN_MAX,
    PATTERN_FORM,
    Ambiguous,
    BadBody,
    Limits,
    LimitsError,
    OverLimit,
    Parsed,
    Pattern,
    Unsupported,
    fold,
    inspect,
    normalise_name,
    overlaps,
    parse_body,
    shared_name,
    shown_model,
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


def check(raw: bytes, *, v1: bool = False, limits: FakeLimits | Limits | None = None) -> None:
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


@pytest.mark.td("N9")
@pytest.mark.parametrize(
    ("model", "shown"),
    [
        ("", ""),
        ("m" * 256, "m" * 256),  # exactly the bound: unchanged, no marker
        ("m" * 257, "m" * 256 + "\u2026"),
        ("m" * 10_000, "m" * 256 + "\u2026"),
        ("\u00e9" * 256, "\u00e9" * 256),  # 512 bytes in UTF-8, but 256 characters
        ("\u00e9" * 257, "\u00e9" * 256 + "\u2026"),
        ("\U0001f600" * 300, "\U0001f600" * 256 + "\u2026"),  # four bytes each
        # #209: a lone surrogate escape becomes U+FFFD, as Go reads it; one character for one
        ("m\ud800", "m\ufffd"),
        ("\udfff" + "m" * 255, "\ufffd" + "m" * 255),
        ("\ud83d" * 257, "\ufffd" * 256 + "\u2026"),
        ("\U0001f600", "\U0001f600"),  # a pair `json.loads` joined is a character, kept
    ],
)
def test_shown_model_keeps_256_characters(model: str, shown: str) -> None:
    """#144's pre-review: the holder, the log line and the 422 keep a `model`'s first 256
    characters (code points, not bytes), and mark a longer one with `…`."""
    assert MODEL_SHOWN_MAX == 256
    assert shown_model(model) == shown


@pytest.mark.td("N9")
def test_over_limit_names_the_model_cut_but_matches_it_whole() -> None:
    """`limit_for` is asked about the whole `model`; `OverLimit`'s message carries it cut."""
    model = "m" * 300
    limits = FakeLimits({model: 1})
    with pytest.raises(OverLimit) as info:
        check(f'{{"model":"{model}","num_ctx":2}}'.encode(), limits=limits)
    assert limits.asked == [model]
    assert str(info.value) == f"num_ctx 2 is over this node's limit for {'m' * 256}\u2026"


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


# --- N5: the limits in the configuration (§2.2) ------------------------------------------------

P = "SERIATIM_NODE_"
FLAG = {P + "ALLOW_UNAUTHENTICATED": "true"}
GOOD = [("qwen2.5:*", 32768), ("llama3.1:8b", 16384), ("hf.co/org/*:q4_k_m", 1)]


def config_file(tmp_path, text: str) -> dict[str, str]:
    """The flag (no keys needed) and a `SERIATIM_NODE_CONFIG` file holding `text`."""
    path = tmp_path / "node.toml"
    path.write_text(text, encoding="utf-8")
    return FLAG | {P + "CONFIG": str(path)}


def refused(environ: dict[str, str]) -> str:
    with pytest.raises(ConfigError) as e:
        load_settings(environ)
    return str(e.value)


def table(**fields: str) -> str:
    """One `[[num_ctx_limits]]` table; each value is written as given, as TOML."""
    return "[[num_ctx_limits]]\n" + "".join(f"{name} = {value}\n" for name, value in fields.items())


def warnings_in(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.td("N5")
def test_limits_load_in_order(tmp_path) -> None:
    """N5 (REQ-23): valid tables load in order, and `Settings.limits()` checks with them."""
    settings = load_settings(config_file(tmp_path, limit_tables(GOOD)))
    assert settings.num_ctx_limits == tuple(NumCtxLimit(pattern=p, max=m) for p, m in GOOD)
    limits = settings.limits()
    assert isinstance(limits, Limits)
    assert limits.patterns == tuple(Pattern(p, m) for p, m in GOOD)
    assert load_settings(FLAG).limits() is None  # none configured: nothing is checked


BAD_PATTERNS = [
    ('"qwen 2:*"', "'qwen 2:*' does not match ^[a-z0-9_.:/*-]{1,200}$"),
    ('"qwen2.5:é"', "'qwen2.5:é' does not match ^[a-z0-9_.:/*-]{1,200}$"),
    ('"a:b\\n"', "'a:b\\n' does not match ^[a-z0-9_.:/*-]{1,200}$"),
    ('""', "'' does not match ^[a-z0-9_.:/*-]{1,200}$"),
    (f'"a:{"b" * 199}"', f"'a:{'b' * 199}' does not match ^[a-z0-9_.:/*-]{{1,200}}$"),
    ('"Qwen2.5:*"', "'Qwen2.5:*' is not in normal form; write 'qwen2.5:*'"),
    ('"QWEN2.5:*"', "'QWEN2.5:*' is not in normal form; write 'qwen2.5:*'"),
    ('"library/llama3:8b"', "'library/llama3:8b' is not in normal form; write 'llama3:8b'"),
    (
        '"registry.ollama.ai/library/llama3:8b"',
        "'registry.ollama.ai/library/llama3:8b' is not in normal form; write 'llama3:8b'",
    ),
    (
        '"registry.ollama.ai/org/llama3:8b"',
        "'registry.ollama.ai/org/llama3:8b' is not in normal form; write 'org/llama3:8b'",
    ),
    ('"llama3"', "'llama3' is not in normal form; write 'llama3:latest'"),
    ('"hf.co/org/repo"', "'hf.co/org/repo' is not in normal form; write 'hf.co/org/repo:latest'"),
    ('"*/repo"', "'*/repo' is not in normal form; write '*/repo:latest'"),
    ('"llama3:8b/x"', "'llama3:8b/x' is not in normal form; write 'llama3:8b/x:latest'"),
    # No suggestion where the normal form would itself be refused (S3-3): `library/` is
    # dropped once, leaving one; `:latest` would make 207 characters
    ('"library/library/llama3:8b"', "'library/library/llama3:8b' is not in normal form"),
    (f'"{"a" * 200}"', f"'{'a' * 200}' is not in normal form"),
    ('"Llama3*"', "'Llama3*' is not in normal form; write 'llama3*'"),  # a `*` may be the tag
    (f'"{"a" * 193}"', f"'{'a' * 193}' is not in normal form; write '{'a' * 193}:latest'"),
]


@pytest.mark.td("N5")
@pytest.mark.parametrize(("pattern", "message"), BAD_PATTERNS)
def test_a_pattern_not_in_form_is_refused(tmp_path, pattern, message) -> None:
    """N5: a bad character or length, upper case, a prefix Ollama drops, or no tag (without a
    `*` in the last segment) → exit 2 naming the table, with the normal form where one exists.
    """
    text = limit_tables(GOOD[:1]) + table(pattern=pattern, max="1")
    assert refused(config_file(tmp_path, text)) == f"{LIMITS_VAR}[1].pattern: {message}"


@pytest.mark.td("N5")
@pytest.mark.parametrize("pattern", ['a"b:1', "a\\b:1", "a\nb:1"])
def test_limit_tables_quotes_a_pattern_for_the_form_check(tmp_path, pattern) -> None:
    """`harness.limit_tables` writes `pattern` as a TOML string (JSON's escapes), so a `"` or
    a `\\` reaches the pattern check rather than failing as bad TOML."""
    message = refused(config_file(tmp_path, limit_tables([(pattern, 1)])))
    assert message == f"{LIMITS_VAR}[0].pattern: {pattern!r} does not match {PATTERN_FORM}"


@pytest.mark.td("N5")
@pytest.mark.parametrize(
    "pattern", ["llama3:latest", "*", "llama3*", "org/*", "hf.co/org/repo:*", "a-b_c.d:e"]
)
def test_patterns_in_normal_form_load(tmp_path, pattern) -> None:
    """N5: a tag, or a `*` in the last segment that may match one, is normal form."""
    settings = load_settings(config_file(tmp_path, limit_tables([(pattern, 1)])))
    assert settings.num_ctx_limits == (NumCtxLimit(pattern=pattern, max=1),)


MAX_TOO_BIG = 2**31
BAD_FIELDS = [
    ({"max": "0"}, "max", "Input should be greater than or equal to 1"),
    ({"max": "-1"}, "max", "Input should be greater than or equal to 1"),
    ({"max": str(MAX_TOO_BIG)}, "max", "Input should be less than or equal to 2147483647"),
    ({"max": '"1"'}, "max", "Input should be a valid integer"),
    ({"max": "1.0"}, "max", "Input should be a valid integer"),
    ({"max": "true"}, "max", "Input should be a valid integer"),
    ({"max": None}, "max", "Field required"),
    ({"pattern": "1"}, "pattern", "Input should be a valid string"),
    ({"pattern": None}, "pattern", "Field required"),
]


@pytest.mark.td("N5")
@pytest.mark.parametrize(("fields", "field", "message"), BAD_FIELDS)
def test_a_bad_field_names_its_table(tmp_path, fields, field, message) -> None:
    """N5 (Q11): `max` is an integer from 1 to 2³¹−1, never a string, float or boolean; both
    fields are required."""
    values = {"pattern": '"llama3:8b"', "max": "1"} | fields
    text = limit_tables(GOOD[:1]) + table(**{k: v for k, v in values.items() if v is not None})
    assert refused(config_file(tmp_path, text)) == f"{LIMITS_VAR}[1].{field}: {message}"


@pytest.mark.td("N5")
def test_the_bounds_of_max_are_accepted(tmp_path) -> None:
    text = limit_tables([("a:1", 1), ("a:2", MAX_LIMIT)])
    assert MAX_LIMIT == 2**31 - 1
    assert [x.max for x in load_settings(config_file(tmp_path, text)).num_ctx_limits] == [
        1,
        MAX_LIMIT,
    ]


@pytest.mark.td("N5")
def test_limits_must_be_tables(tmp_path) -> None:
    message = refused(config_file(tmp_path, 'num_ctx_limits = "x"\n'))
    assert message.startswith(f"{LIMITS_VAR}: "), message


UNKNOWN = "zq-unknown-name"  # a name that appears nowhere else


@pytest.mark.td("N5")
def test_an_unknown_key_is_never_named(tmp_path, node_env, monkeypatch, capsys, caplog) -> None:
    """N5: an unknown key shows as `<unknown field>`, and its name is in no output."""
    text = limit_tables(GOOD[:1]) + table(pattern='"llama3:8b"', max="1", **{UNKNOWN: '"v"'})
    environ = config_file(tmp_path, text)
    message = refused(environ)
    assert message == f"{LIMITS_VAR}[1].<unknown field>: Extra inputs are not permitted"
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    with caplog.at_level(logging.DEBUG):
        assert app.main([]) == 2
    out, err = capsys.readouterr()
    assert err == f"seriatim-node: {message}\n"
    assert UNKNOWN not in out + err + caplog.text
    assert node_env == [] and app._SINGLETON_FD is None


def tables_of(n: int) -> str:
    return limit_tables([(f"m{i}:1b", 1) for i in range(n)])


@pytest.mark.td("N5")
def test_at_most_256_patterns(tmp_path) -> None:
    limits = load_settings(config_file(tmp_path, tables_of(256))).limits()
    assert limits is not None and len(limits.patterns) == 256
    message = refused(config_file(tmp_path, tables_of(257)))
    assert message == f"{LIMITS_VAR}: at most 256 patterns, not 257"


@pytest.mark.td("N5")
def test_a_repeated_pattern_is_refused(tmp_path) -> None:
    text = limit_tables([("qwen2.5:*", 1), ("llama3:8b", 2), ("qwen2.5:*", 3)])
    message = refused(config_file(tmp_path, text))
    assert message == f"{LIMITS_VAR}[2].pattern: 'qwen2.5:*' is repeated: it is [0] too"


@pytest.mark.td("N5")
@pytest.mark.parametrize("value", ['[{"pattern":"qwen2.5:*","max":1}]', "x", ""])
def test_limits_in_the_environment_are_refused(tmp_path, value) -> None:
    """N5 (Q10): limits are set in the file only, as keys are."""
    environ = config_file(tmp_path, limit_tables(GOOD)) | {LIMITS_VAR: value}
    message = refused(environ)
    assert message == f"{LIMITS_VAR}: limits are set in the {P}CONFIG file only"


@pytest.mark.td("N5")
def test_the_startup_warning_comes_after_step_8(tmp_path, caplog) -> None:
    """N5: with the flag set, the startup warning is still logged last, so limits that step 8
    refuses log none. Step 8 comes after the keys (step 7)."""
    overlapping = limit_tables([("qwen2.5:*", 1), ("qwen*", 2)])
    with caplog.at_level(logging.WARNING, logger="seriatim_node.config"):
        message = refused(config_file(tmp_path, overlapping))
    assert message.startswith(f"{LIMITS_VAR}[1].pattern: ")
    assert warnings_in(caplog) == []
    with caplog.at_level(logging.WARNING, logger="seriatim_node.config"):
        load_settings(config_file(tmp_path, limit_tables(GOOD)))
    assert warnings_in(caplog) == [ALLOW_WARNING]
    no_flag = {P + "CONFIG": config_file(tmp_path, overlapping)[P + "CONFIG"]}
    assert refused(no_flag) == NO_KEYS  # step 7 refuses first


@pytest.mark.td("N5")
@pytest.mark.parametrize(
    ("patterns", "where", "message"),
    [
        ([Pattern("a:b", 0)], "[0].max", f"must be an integer from 1 to {MAX_LIMIT}"),
        ([Pattern("a:b", MAX_LIMIT + 1)], "[0].max", f"must be an integer from 1 to {MAX_LIMIT}"),
        ([Pattern("a:b", True)], "[0].max", f"must be an integer from 1 to {MAX_LIMIT}"),
        ([Pattern("a:b", 1.0)], "[0].max", f"must be an integer from 1 to {MAX_LIMIT}"),
        (
            [Pattern("a:b", 1), Pattern("A:c", 1)],
            "[1].pattern",
            "'A:c' is not in normal form; write 'a:c'",
        ),
        ([Pattern(f"m{i}:1", 1) for i in range(257)], "", "at most 256 patterns, not 257"),
    ],
)
def test_limits_refuses_what_settings_would(patterns, where, message) -> None:
    """N5: `Limits` itself checks the form, bounds and count, for limits built without
    `load_settings`; its `where` names the table, or is empty for the list."""
    with pytest.raises(LimitsError) as e:
        Limits(patterns)
    assert (e.value.where, str(e.value)) == (where, message)
    assert isinstance(e.value, ValueError)
    assert Limits([Pattern("a:b", 1), Pattern("a:c", MAX_LIMIT)]).limit_for("a:c") == MAX_LIMIT


# --- N6: the overlap test (§2.1) ---------------------------------------------------------------


OVERLAPS = [
    ("qwen2.5:*", "qwen*", "qwen2.5:"),
    ("*:q4*", "llama3*", "llama3:q4"),
    ("qwen2.5:*", "llama3:*", None),
    ("*", "llama3:8b", "llama3:8b"),
    ("*", "*", ""),
    ("*", "a*b", "ab"),
    ("**", "*", ""),
    ("llama3:8b", "llama3:8b", "llama3:8b"),
    ("qwen*", "qwen*", "qwen"),
    ("llama3:8b", "llama3:70b", None),
    ("llama3:8b", "llama3:8b-q4", None),
    ("aaaaa*", "*bbbbb", "aaaaabbbbb"),
    ("*a", "b*", "ba"),
    ("a*b", "a*c", None),
    ("*a*", "*b*", "ba"),
    ("a*a", "a", None),
    ("a*a", "aa", "aa"),
    ("a*:*b", "a:b", "a:b"),
    ("*/m:*", "org/m:7b", "org/m:7b"),
]


@pytest.mark.td("N6")
@pytest.mark.parametrize(("a", "b", "shared"), OVERLAPS)
def test_overlaps_table(a, b, shared) -> None:
    """N6 (REQ-8): §2.1's examples, `*` with anything, identical patterns, disjoint tags, and
    `aaaaa*` with `*bbbbb`, which share only `aaaaabbbbb` and longer names. The name given is
    a shortest one; it is in either order."""
    assert overlaps(a, b) is (shared is not None)
    assert overlaps(b, a) is (shared is not None)
    assert shared_name(a, b) == shared
    if shared is not None:
        assert len(shared_name(b, a) or "") == len(shared)


def lit(pattern: str) -> int:
    return len(pattern.replace("*", ""))


def glob(pattern: str) -> re.Pattern[str]:
    """The oracle's matcher, independent of `Pattern.matches`: `*` as `.*`."""
    return re.compile("".join(".*" if c == "*" else re.escape(c) for c in pattern), re.DOTALL)


def brute_force(a: str, b: str) -> str | None:
    """A shortest name over `{a, b, :}` that both match, trying every name of length up to
    `lit(a) + lit(b)` (§2.1, N6's oracle), or None."""
    ga, gb = glob(a), glob(b)
    for n in range(lit(a) + lit(b) + 1):
        for chars in itertools.product("ab:", repeat=n):
            name = "".join(chars)
            if ga.fullmatch(name) and gb.fullmatch(name):
                return name
    return None


PATTERNS = st.text(alphabet="ab:*", min_size=1, max_size=5)


@pytest.mark.td("N6")
@settings(max_examples=300, deadline=None)
@given(PATTERNS, PATTERNS)
def test_overlaps_agrees_with_brute_force(a: str, b: str) -> None:
    """N6: Hypothesis over patterns of up to 5 characters from `{a, b, :, *}`; `overlaps`
    equals the brute force, and `shared_name` is a shortest name both match."""
    expected = brute_force(a, b)
    assert overlaps(a, b) is (expected is not None)
    shared = shared_name(a, b)
    if expected is None:
        assert shared is None
    else:
        assert shared is not None and len(shared) == len(expected)
        assert glob(a).fullmatch(shared) and glob(b).fullmatch(shared)


@pytest.mark.td("N6")
def test_an_overlapping_pair_exits_2(tmp_path, node_env, monkeypatch, capsys) -> None:
    """N6: a config with an overlapping pair → exit 2, naming both and a shared name."""
    environ = config_file(
        tmp_path, limit_tables([("llama3:8b", 1), ("qwen2.5:*", 2), ("qwen*", 3)])
    )
    expected = f"{LIMITS_VAR}[2].pattern: 'qwen*' overlaps [1] 'qwen2.5:*': both match 'qwen2.5:'"
    assert refused(environ) == expected
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    assert app.main([]) == 2
    assert capsys.readouterr().err == f"seriatim-node: {expected}\n"
    assert node_env == [] and app._SINGLETON_FD is None


# --- N7: names and limit_for (§2.1) ------------------------------------------------------------


@pytest.mark.td("N7")
@pytest.mark.parametrize(
    ("name", "normal"),
    [
        ("Llama3", "llama3:latest"),
        ("llama3", "llama3:latest"),
        ("library/llama3", "llama3:latest"),
        ("registry.ollama.ai/library/llama3:latest", "llama3:latest"),
        ("registry.ollama.ai/llama3", "llama3:latest"),
        ("REGISTRY.OLLAMA.AI/LIBRARY/Llama3:8B", "llama3:8b"),
        ("library/registry.ollama.ai/x", "registry.ollama.ai/x:latest"),  # in that order only
        ("hf.co/Org/Repo:Q4_K_M", "hf.co/org/repo:q4_k_m"),
        ("hf.co/org/repo", "hf.co/org/repo:latest"),
        ("org/library/m", "org/library/m:latest"),
        ("qwen2.5:0.5b", "qwen2.5:0.5b"),
        ("a:b/c", "a:b/c:latest"),  # only the last segment's tag counts
        ("Kwen", "Kwen:latest"),  # ASCII letters only: the Kelvin sign is kept
        ("", ":latest"),
        ("llama*", "llama*:latest"),  # a `*` in a name is no wildcard
    ],
)
def test_normalise_name(name, normal) -> None:
    """N7 (Q1): Ollama's short form; `hf.co/…` keeps its host."""
    assert normalise_name(name) == normal


@pytest.mark.td("N7")
def test_limit_for() -> None:
    """N7: each pattern's `max`, after normalising the name; None for no match, an empty
    name, or no limits."""
    limits = Limits([Pattern(p, m) for p, m in GOOD + [("llama3:latest", 7)]])
    assert limits.limit_for("Qwen2.5:0.5B") == 32768
    assert limits.limit_for("library/qwen2.5:7b") == 32768
    assert limits.limit_for("llama3.1:8b") == 16384
    assert limits.limit_for("registry.ollama.ai/library/llama3.1:8b") == 16384
    assert limits.limit_for("hf.co/Org/Repo:Q4_K_M") == 1
    assert limits.limit_for("Llama3") == 7
    assert limits.limit_for("llama3.1:70b") is None
    assert limits.limit_for("qwen2.5") == 32768  # qwen2.5:latest
    assert limits.limit_for("qwen2") is None
    assert limits.limit_for("") is None
    assert Limits([Pattern("*", 5)]).limit_for("") is None
    assert Limits([Pattern("*", 5)]).limit_for("x") == 5
    assert Limits([]).limit_for("qwen2.5:0.5b") is None


@pytest.mark.td("N7")
def test_inspect_with_the_real_limits() -> None:
    """N7: `inspect` gets the `max` of the pattern the normalised `model` matches."""
    limits = Limits([Pattern("qwen2.5:*", 32768)])
    with pytest.raises(OverLimit) as info:
        check(b'{"model":"Qwen2.5:0.5B","options":{"num_ctx":32769}}', limits=limits)
    assert info.value.limit == 32768
    assert str(info.value) == "num_ctx 32769 is over this node's limit for Qwen2.5:0.5B"
    check(b'{"model":"Qwen2.5:0.5B","options":{"num_ctx":32768}}', limits=limits)
    check(b'{"model":"llama3","options":{"num_ctx":99999}}', limits=limits)


@pytest.mark.td("N7")
@pytest.mark.parametrize(
    ("pattern", "name", "matches"),
    [
        ("a:b", "a:b", True),
        ("a:b", "a:bc", False),
        ("a*", "a", True),
        ("*b", "b", True),
        ("a*b", "ab", True),
        ("a*b", "b", False),
        ("ab*ba", "aba", False),  # the first and last runs never share a character
        ("ab*ba", "abba", True),
        ("a*b*c", "acb", False),
        ("a*b*c", "abbc", True),
        ("*/*", "org/m:1", True),
        ("org/*", "org/a/b:1", True),  # `*` matches `/` too
        ("ab*b*c", "abc", False),  # a middle run starts after the first run
        ("a*b*bc", "abc", False),  # and ends before the last one
        ("*a*b*", "aba", True),  # each run is found leftmost
        ("*a*a*", "a", False),  # and the next is found after it
        ("*ab*ab*", "ab", False),
        ("*ab*ab*", "abab", True),
    ],
)
def test_pattern_matches(pattern, name, matches) -> None:
    assert Pattern(pattern, 1).matches(name) is matches


@pytest.mark.td("N7")
@settings(max_examples=300)
@given(st.text(alphabet="ab:/*", max_size=6), st.text(alphabet="ab:/", max_size=10))
def test_pattern_matches_agrees_with_a_regex(pattern: str, name: str) -> None:
    """N7: `Pattern.matches` equals a regex with `*` as `.*`."""
    assert Pattern(pattern, 1).matches(name) is bool(glob(pattern).fullmatch(name))


# --- From S3-3: configured limits start (TD-slice-3 §9, "The S3-2 guard"; no TD ID) ------------


@pytest.fixture
def node_env(monkeypatch):
    """A real `os.environ` without any `SERIATIM_NODE_*`, for `main()`; uvicorn never runs
    (the fake records its call), and a lock that `main()` takes is closed afterwards."""
    for name in list(os.environ):
        if name.startswith(P):
            monkeypatch.delenv(name)
    monkeypatch.setattr(app, "_SINGLETON_FD", None)
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(app.uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    yield calls
    if app._SINGLETON_FD is not None:
        os.close(app._SINGLETON_FD)


@pytest.mark.parametrize("with_keys", [False, True])
def test_main_serves_with_limits_configured(
    node_env, monkeypatch, tmp_path, capsys, with_keys
) -> None:
    """S3-3 removed S3-2's guard: a node with limits starts, and the app checks with them."""
    keys = key_tables([("client-a", "infer", new_key())]) if with_keys else ""
    environ = config_file(tmp_path, keys + limit_tables(GOOD)) | {P + "LOCK_DIR": str(tmp_path)}
    assert load_settings(environ).limits() is not None
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    assert app.main([]) == 0
    assert capsys.readouterr().err == ""
    assert len(node_env) == 1 and app._SINGLETON_FD is not None


def test_create_app_refuses_limits_settings_would_refuse() -> None:
    """Fail closed (TD-slice-3 §2.2): `Settings` built directly, without `load_settings`'s step
    8, with overlapping patterns → `ConfigError` naming the table, as step 8's would."""
    settings = load_settings(FLAG).model_copy(
        update={
            "num_ctx_limits": (
                NumCtxLimit(pattern="qwen2.5:*", max=1),
                NumCtxLimit(pattern="qwen*", max=2),
            )
        }
    )
    with pytest.raises(ConfigError) as e:
        app.create_app(settings)
    assert str(e.value) == (
        f"{LIMITS_VAR}[1].pattern: 'qwen*' overlaps [0] 'qwen2.5:*': both match 'qwen2.5:'"
    )
