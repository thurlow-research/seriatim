"""The `num_ctx` step over real sockets (TD-slice-3 §3, §4, §8): N8 to N10.

The real sidecar on a loopback port, in front of `fake_ollama` (TD-slice-1 §7), on a ready gate
with a fake clock, so a slot that started to drain would never be free again within a test:
`all_free` straight after a refusal shows it was freed with no drain. Each error body is also
checked against the contract by `conftest.py`'s K-OAS2 hook.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time

import httpx
import pytest
from harness import (
    WAIT_S,
    Hold,
    all_free,
    log_lines,
    raw_exchange,
    ready_gate,
    status,
    wait_for,
)

from seriatim_node import proxy
from seriatim_node.app import ErrorCode
from seriatim_node.auth import new_key
from seriatim_node.num_ctx import MODEL_SHOWN_MAX, parse_body

LIMITS = [("qwen2.5:*", 32768), ("llama3.1:8b", 16384)]
OK = b'{"done":true}'
VERSION_OK = status(200, b'{"version":"0.40.19"}', [(b"content-type", b"application/json")])
NATIVE = ["/api/generate", "/api/chat", "/api/embed", "/api/embeddings"]
V1 = ["/v1/chat/completions", "/v1/completions", "/v1/embeddings"]
UNSUPPORTED_HINT = "use the native /api/chat (or /api/generate, /api/embed) with options.num_ctx"


def _script_ok(fake) -> None:
    for path in NATIVE + V1 + ["/api/create", "/api/new-feature"]:
        fake.script("POST", path, status(200, OK))


def _post(car, path: str, body: bytes, rid: str, headers: dict | None = None) -> httpx.Response:
    return httpx.post(
        car.url + path,
        content=body,
        headers={"x-request-id": rid} | (headers or {}),
        timeout=WAIT_S,
    )


def _refused_with_body(car, path: str, body: bytes, rid: str, headers: dict | None = None) -> int:
    """The status of a `POST` with a body that the sidecar refuses before reading it. The whole
    request goes out in one write, so its bytes are in before the refusal's close: httpx would
    write the body after the headers, and on Windows the close's reset can then drop the
    refusal before the client reads it (#122, `refused_post`'s docstring)."""
    head = {"host": "sidecar", "x-request-id": rid, "content-length": str(len(body))}
    lines = [f"POST {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in (head | (headers or {})).items()]
    return raw_exchange(car.port, ("\r\n".join(lines) + "\r\n\r\n").encode() + body).status


def _in_background(fn, *args, **kwargs) -> concurrent.futures.Future:
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn, *args, **kwargs)
    pool.shutdown(wait=False)
    return future


class Log:
    """The request lines written since it was made."""

    def __init__(self, capsys) -> None:
        self.capsys = capsys
        self.text = ""
        capsys.readouterr()

    def line(self, rid: str) -> dict:
        """The one line for `rid`, waited for: a reply's line follows its write."""

        def found() -> list[dict]:
            self.text += self.capsys.readouterr().out
            return [d for d in log_lines(self.text) if d["request_id"] == rid]

        wait_for(found)
        (line,) = found()
        return line


def _assert_model_after_client(line: dict, model: str | None) -> None:
    keys = list(line)
    assert keys.index("model") == keys.index("client") + 1  # TD-slice-3 Appendix A
    assert line["model"] == model


# --- N8: the replies, the slot and the bytes (§4, §5) ------------------------------------------

OVER = b'{"model":"qwen2.5:0.5b","messages":[],"options":{"num_ctx":40000}}'
WITHIN = b'{"model":"qwen2.5:0.5b","messages":[],"options":{"num_ctx":32768}}'


@pytest.mark.td("N8")
def test_n8_over_the_limit_is_a_422_refused_and_the_slot_is_free_at_once(
    fake_ollama, sidecar, capsys
):
    """REQ-8, REQ-10: Appendix A's 422, `X-Seriatim-Gate: refused` (the existing `_FIXED_GATE`
    mapping; S3-3 adds no branch of its own), Ollama not contacted, and the slot freed with no
    drain, so the next request is admitted at once."""
    _script_ok(fake_ollama)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=LIMITS)
    log = Log(capsys)
    resp = _post(car, "/api/chat", OVER, "n8-over")
    assert resp.status_code == 422
    assert resp.headers.get_list("x-seriatim-gate") == ["refused"]
    assert resp.headers.get_list("x-seriatim-node") == ["node-a"]
    assert resp.headers.get("connection") != "close"  # the body was read whole
    assert resp.json() == {
        "error": "num_ctx 40000 is over this node's limit for qwen2.5:0.5b",
        "error_code": "NUM_CTX_EXCEEDS_LIMIT",
        "retryable": False,
        "replay_safe": True,
        "source": "sidecar",
        "node": "node-a",
        "limit": 32768,
        "hint": "lower num_ctx to at most 32768 on this node",
    }
    assert fake_ollama.requests == []
    assert all_free(gate)  # no drain: the fake clock never moves
    line = log.line("n8-over")
    assert (line["level"], line["outcome"], line["status"], line["slot_end"]) == (
        "INFO", "num_ctx_limit", 422, "free",
    )  # fmt: skip
    assert line["bytes_in"] == len(OVER)
    _assert_model_after_client(line, "qwen2.5:0.5b")
    nxt = _post(car, "/api/chat", WITHIN, "n8-next")
    assert (nxt.status_code, nxt.content) == (200, OK)
    assert nxt.headers.get_list("x-seriatim-gate") == ["acquired"]
    (req,) = fake_ollama.requests
    assert req.body == WITHIN


# Long `model`s (#144's pre-review): each matches `qwen2.5:*` whole, but is stored, logged and
# echoed as its first 256 characters and `…`. One is non-ASCII: the cut counts characters.
LONG_ASCII = "qwen2.5:" + "x" * 10_000
LONG_WIDE = "qwen2.5:" + "\u00e9" * 300  # é: two bytes in UTF-8, one character
LONG_MODELS = [
    (LONG_ASCII, "qwen2.5:" + "x" * (MODEL_SHOWN_MAX - 8) + "\u2026"),
    (LONG_WIDE, "qwen2.5:" + "\u00e9" * (MODEL_SHOWN_MAX - 8) + "\u2026"),
]


def _model_body(model: str, num_ctx: int) -> bytes:
    return json.dumps(
        {"model": model, "options": {"num_ctx": num_ctx}}, ensure_ascii=False
    ).encode()


@pytest.mark.td("N8")
@pytest.mark.parametrize(("model", "shown"), LONG_MODELS, ids=["ascii", "non-ascii"])
def test_n8_a_long_model_is_matched_whole_and_echoed_cut(
    model, shown, fake_ollama, sidecar, capsys
):
    """The 422 matches the whole `model` against `qwen2.5:*`, but its `error` and the line's
    `model` carry only `shown_model`'s form: 256 characters and `…`."""
    _script_ok(fake_ollama)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=LIMITS)
    log = Log(capsys)
    body = _model_body(model, 40000)
    resp = _post(car, "/api/chat", body, "n8-long")
    assert resp.status_code == 422
    doc = resp.json()
    assert doc["error"] == f"num_ctx 40000 is over this node's limit for {shown}"
    assert (doc["limit"], doc["hint"]) == (32768, "lower num_ctx to at most 32768 on this node")
    assert len(shown) == MODEL_SHOWN_MAX + 1
    assert fake_ollama.requests == []
    assert all_free(gate)
    line = log.line("n8-long")
    assert (line["outcome"], line["bytes_in"]) == ("num_ctx_limit", len(body))
    _assert_model_after_client(line, shown)


FOUR_HUNDREDS = [
    # (path, body, code, hint)
    ("/api/chat", b'{"model":', ErrorCode.BAD_REQUEST_BODY, None),
    ("/api/chat", b'{"options":{"num_ctx":1}}', ErrorCode.BAD_REQUEST_BODY, None),  # no model
    ("/api/generate", b'{"model":"","options":{"num_ctx":1}}', ErrorCode.BAD_REQUEST_BODY, None),
    ("/api/chat", b"\xff\xfe", ErrorCode.BAD_REQUEST_BODY, None),
    ("/api/generate", b'{"model":"m","model":"m"}', ErrorCode.NUM_CTX_AMBIGUOUS, None),
    ("/api/embed", b'{"model":"m","options":{},"OPTIONS":{}}', ErrorCode.NUM_CTX_AMBIGUOUS, None),
    (
        "/api/embeddings",
        b'{"model":"m","options":{"num_ctx":"4096"}}',
        ErrorCode.NUM_CTX_AMBIGUOUS,
        None,
    ),
    (
        "/api/chat",
        b'{"model":"m","num_ctx":1,"options":{"num_ctx":1}}',
        ErrorCode.NUM_CTX_AMBIGUOUS,
        None,
    ),
    ("/api/chat", b'{"model":"m","options":[]}', ErrorCode.NUM_CTX_AMBIGUOUS, None),
    (
        "/v1/chat/completions",
        b'{"model":"m","num_ctx":1}',
        ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE,
        UNSUPPORTED_HINT,
    ),
    (
        "/v1/completions",
        b'{"model":"m","options":{"num_ctx":1}}',
        ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE,
        UNSUPPORTED_HINT,
    ),
    ("/v1/embeddings", b"", ErrorCode.BAD_REQUEST_BODY, None),
    ("/v1/chat/completions", b"[]", ErrorCode.BAD_REQUEST_BODY, None),
]


NOT_JSON = "the body is not standard JSON"
NO_MODEL = "the body has no model, which this node's num_ctx limits need"
ON_V1 = "num_ctx is not supported on the /v1 routes"
# Each refused body's `error`: the fixed text of `num_ctx.py`'s exception (§2.1, S3-1).
MESSAGES = {
    b'{"model":': NOT_JSON,
    b'{"options":{"num_ctx":1}}': NO_MODEL,  # on /v1: ON_V1, below
    b'{"model":"","options":{"num_ctx":1}}': NO_MODEL,
    b"\xff\xfe": "the body is not UTF-8",
    b'{"model":"m","model":"m"}': "the body gives model more than once",
    b'{"model":"m","options":{},"OPTIONS":{}}': "the body gives options more than once",
    b'{"model":"m","options":{"num_ctx":"4096"}}': "num_ctx is not a positive integer",
    b'{"model":"m","num_ctx":1,"options":{"num_ctx":1}}': (
        "num_ctx is given both at the top level and in options"
    ),
    b'{"model":"m","options":[]}': "options is not an object",
    b'{"model":"m","num_ctx":1}': ON_V1,
    b'{"model":"m","options":{"num_ctx":1}}': ON_V1,
    '{"OPTIONſ":{"num_ctx":1}}'.encode(): ON_V1,
    b"": NOT_JSON,
    b'{"a":': NOT_JSON,
    b"[]": "the body is not a JSON object",
}


def _assert_400(
    resp: httpx.Response, line: dict, code: ErrorCode, hint: str | None, message: str
) -> None:
    assert resp.status_code == 400, resp.content
    assert resp.headers.get_list("x-seriatim-gate") == ["acquired"]
    doc = resp.json()
    assert (doc["error_code"], doc["error"]) == (code.value, message)
    assert (doc["retryable"], doc["replay_safe"]) == (False, True)
    assert doc.get("hint") == hint
    assert "limit" not in doc
    assert (line["level"], line["outcome"], line["status"], line["slot_end"]) == (
        "INFO", "rejected", 400, "free",
    )  # fmt: skip


@pytest.mark.td("N8")
@pytest.mark.parametrize(("path", "body", "code", "hint"), FOUR_HUNDREDS)
def test_n8_each_400_is_acquired_with_nothing_sent_and_the_slot_freed(
    path, body, code, hint, fake_ollama, sidecar, capsys
):
    """§4's three 400s, with limits: `acquired` (the slot was taken), nothing sent upstream,
    the slot free with no drain."""
    _script_ok(fake_ollama)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=LIMITS)
    log = Log(capsys)
    resp = _post(car, path, body, "n8-400")
    _assert_400(resp, log.line("n8-400"), code, hint, MESSAGES[body])
    assert fake_ollama.requests == []
    assert all_free(gate)


# Accepted bodies (§5): each reaches Ollama byte for byte. Unusual key order, whitespace and
# escapes; N1's and N2's accepted shapes; and a model no pattern matches, which is not limited.
ACCEPTED = [
    (
        "/api/chat",
        b' { "options" : {"num_ctx":32768 } ,\n\t"model":"qwen2.5:0.5b" ,'
        b' "messages":[{"role":"user","content":"\\u00e9\\n\\"x\\""}] }\r\n',
    ),
    ("/api/generate", b'{"model":"Qwen2.5:0.5B","prompt":"p","options":{"num_ctx":1}}'),
    ("/api/chat", b'{"model":"llama3","options":{"num_ctx":99999}}'),  # matches no pattern
    ("/api/chat", b'{"messages":[]}'),  # no num_ctx: no model needed
    ("/api/chat", b'{"model":"qwen2.5:0.5b","options":{"NUM_CTX":99999}}'),  # Ollama ignores it
    ("/api/chat", b'{"model":"qwen2.5:0.5b","options":null}'),  # null is absent (Q7)
    ("/api/chat", '{"model":"qwen2.5:0.5b","options":{},"optıons":{"num_ctx":99999}}'.encode()),
    ("/api/embed", b'{"model":"qwen2.5:0.5b","input":"x","seed":123456789012345678901234567890}'),
    ("/api/embeddings", b'{"model":"qwen2.5:0.5b","prompt":"x","stream":false,"STREAM":true}'),
    ("/v1/chat/completions", b"{}"),  # S17's body
    ("/v1/completions", b'{"model":"qwen2.5:0.5b","prompt":"p","max_tokens":1}'),
    ("/v1/embeddings", b'{"model":"m","input":["a","b"]}'),
]


@pytest.mark.td("N8")
@pytest.mark.parametrize("limits", [LIMITS, []], ids=["limits", "no-limits"])
@pytest.mark.parametrize(("path", "body"), ACCEPTED)
def test_n8_an_accepted_body_reaches_ollama_unchanged(path, body, limits, fake_ollama, sidecar):
    """REQ-7: reading never changes the bytes; the framing is the body's own length."""
    _script_ok(fake_ollama)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=limits)
    resp = _post(car, path, body, "n8-ok")
    assert (resp.status_code, resp.content) == (200, OK)
    assert resp.headers.get_list("x-seriatim-gate") == ["acquired"]
    (req,) = fake_ollama.requests
    assert req.body == body
    assert [v for k, v in req.headers if k == b"content-length"] == [str(len(body)).encode()]
    wait_for(lambda: all_free(gate))  # a clean end: the lease ends just after the last byte


@pytest.mark.td("N8")
@pytest.mark.parametrize(
    "body",
    [
        b'{"model":"qwen2.5:0.5b","options":{"num_ctx":99999999}}',
        b'{"model":"a","model":"b","options":{"num_ctx":1},"num_ctx":2}',
        b'{"model":"m","options":{"num_ctx":"x"}}',
        b"not json",
        b"",
    ],
)
@pytest.mark.parametrize("path", NATIVE)
def test_n8_with_no_limits_native_bodies_pass_unchecked(path, body, fake_ollama, sidecar):
    """Q2: with no limits, nothing is checked on the native routes (H24 unchanged)."""
    _script_ok(fake_ollama)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate)
    resp = _post(car, path, body, "n8-native")
    assert (resp.status_code, resp.content) == (200, OK)
    (req,) = fake_ollama.requests
    assert req.body == body


@pytest.mark.td("N8")
@pytest.mark.parametrize(
    ("body", "code", "hint"),
    [
        (b'{"model":"m","num_ctx":1}', ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE, UNSUPPORTED_HINT),
        (b'{"options":{"num_ctx":1}}', ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE, UNSUPPORTED_HINT),
        (
            '{"OPTIONſ":{"num_ctx":1}}'.encode(),
            ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE,
            UNSUPPORTED_HINT,
        ),
        (b"", ErrorCode.BAD_REQUEST_BODY, None),  # REQ-9's check needs the body (§3 step 5)
        (b'{"a":', ErrorCode.BAD_REQUEST_BODY, None),
        (b'{"model":"m","model":"m"}', ErrorCode.NUM_CTX_AMBIGUOUS, None),
    ],
)
@pytest.mark.parametrize("path", V1)
def test_n8_with_no_limits_v1_is_still_checked(
    path, body, code, hint, fake_ollama, sidecar, capsys
):
    """REQ-9 has no condition: `/v1` is checked with no limits configured."""
    _script_ok(fake_ollama)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate)
    log = Log(capsys)
    resp = _post(car, path, body, "n8-v1")
    unsupported = code is ErrorCode.NUM_CTX_UNSUPPORTED_ROUTE
    _assert_400(resp, log.line("n8-v1"), code, hint, ON_V1 if unsupported else MESSAGES[body])
    assert fake_ollama.requests == []
    assert all_free(gate)


# --- N9: the holder's model and the log field (§2.3, §2.4) -------------------------------------

HELD = [
    # (path, body, limits, the holder's model)
    ("/api/chat", b'{"model":"Qwen2.5:0.5B","messages":[]}', [], "Qwen2.5:0.5B"),  # Q3 (a)
    ("/api/chat", b'{"model":"Qwen2.5:0.5B","options":{"num_ctx":1}}', LIMITS, "Qwen2.5:0.5B"),
    ("/api/embed", b'{"MODEL":"hf.co/Org/Repo:Q4_K_M"}', [], "hf.co/Org/Repo:Q4_K_M"),
    ("/v1/chat/completions", b'{"model":"Llama3"}', [], "Llama3"),
    ("/api/chat", b'{"model":', [], None),  # unparsable, and no check applies
    ("/api/chat", b'{"model":""}', [], None),
    ("/api/chat", b'{"model":1}', [], None),
    ("/api/chat", b'{"model":"a","model":"b"}', [], None),  # no one model
    ("/api/create", b'{"model":"m","from":"x"}', LIMITS, None),  # never parsed (Q16)
    ("/api/new-feature", b'{"model":"m"}', LIMITS, None),  # an unknown gated pair
    # Long ones, within the limit: matched whole, held and logged cut, sent unchanged.
    pytest.param("/api/chat", _model_body(LONG_ASCII, 1), LIMITS, LONG_MODELS[0][1], id="long"),
    pytest.param("/api/chat", _model_body(LONG_WIDE, 1), [], LONG_MODELS[1][1], id="long-wide"),
]


@pytest.mark.td("N9")
@pytest.mark.parametrize(("path", "body", "limits", "model"), HELD)
def test_n9_the_holder_shows_the_requests_model_raw(
    path, body, limits, model, fake_ollama, sidecar, capsys
):
    """REQ-17, REQ-22: during a held request `gate.slots()` shows the body's `model` as sent
    (not normalised, but cut to 256 characters and `…`), or None; the line has `model` after
    `client`."""
    hold = Hold()
    fake_ollama.script("POST", path, hold)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=limits)
    log = Log(capsys)
    held = _in_background(_post, car, path, body, "n9-held")
    hold.wait_entered()
    (view,) = gate.slots()
    assert view.holder is not None and view.holder.path == path
    assert view.holder.model == model
    hold.release()
    assert held.result(WAIT_S).status_code == 200
    line = log.line("n9-held")
    assert (line["outcome"], line["slot_end"]) == ("ok", "free")
    _assert_model_after_client(line, model)
    (req,) = fake_ollama.requests
    assert req.body == body


@pytest.mark.td("N9")
def test_n9_lines_without_a_body_read_carry_model_null(fake_ollama, sidecar, capsys):
    """`null` where unknown: an auth refusal, a `/seriatim/*` reply, a busy refusal and an
    ungated route are never parsed (TD-slice-3 §2.4)."""
    key = new_key()
    _script_ok(fake_ollama)
    fake_ollama.script("POST", "/api/show", status(200, OK))
    hold = Hold()
    fake_ollama.script("POST", "/api/chat", hold)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, keys=[("client-a", "infer", key)])
    log = Log(capsys)
    bearer = {"authorization": f"Bearer {key}"}
    body = b'{"model":"m"}'
    assert _refused_with_body(car, "/api/chat", body, "n9-401") == 401
    assert _refused_with_body(car, "/seriatim/nope", body, "n9-403", headers=bearer) == 403
    assert _post(car, "/api/show", body, "n9-show", headers=bearer).status_code == 200
    held = _in_background(_post, car, "/api/chat", body, "n9-held", headers=bearer)
    hold.wait_entered()
    assert _post(car, "/api/chat", b"", "n9-429", headers=bearer).status_code == 429
    hold.release()
    assert held.result(WAIT_S).status_code == 200
    for rid in ("n9-401", "n9-403", "n9-show", "n9-429"):
        _assert_model_after_client(log.line(rid), None)
    _assert_model_after_client(log.line("n9-held"), "m")


# --- N10: the parse runs in a worker thread (Q12) ----------------------------------------------

BIG_BYTES = 32 * 2**20


def _big_body() -> bytes:
    """About 32 MiB, in the worst shape for the event loop: one flat array, which CPython's C
    scanner reads without calling back into Python, so it holds the GIL for the whole parse
    (§2.4). With `num_ctx` within the limit, so the request is checked and then sent."""
    head = b'{"model":"qwen2.5:0.5b","options":{"num_ctx":1},"x":['
    n = (BIG_BYTES - len(head) - 2) // 2
    return head + b"0," * (n - 1) + b"0]}"


class Spy:
    """Wraps `proxy.parse_body`: records the thread and times of each parse. With `first`,
    parses that body before the request's own. With `gate`, waits (GIL released) until the test
    sets it before parsing: once the C scanner runs it holds the GIL, so the test thread may not
    run again until the scan ends. With `hold`, waits again (GIL released) after parsing, until
    the test sets it, so the parse call is still in progress while the test asks health."""

    def __init__(
        self,
        first: bytes | None = None,
        gate: threading.Event | None = None,
        hold: threading.Event | None = None,
    ) -> None:
        self.first = first
        self.gate = gate
        self.hold = hold
        self.threads: list[int] = []
        self.started = threading.Event()
        self.ended = threading.Event()
        self.times: list[tuple[float, float]] = []

    def __call__(self, body: bytes):
        self.threads.append(threading.get_ident())
        start = time.perf_counter()
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(WAIT_S)
        try:
            if self.first is not None:
                parse_body(self.first)
            parsed = parse_body(body)
            if self.hold is not None:
                assert self.hold.wait(WAIT_S * 2)
            return parsed
        finally:
            self.times.append((start, time.perf_counter()))
            self.ended.set()


@pytest.mark.td("N10")
def test_n10_health_answers_while_the_parse_call_for_a_32_mib_body_is_open(
    fake_ollama, sidecar, monkeypatch
):
    """Q12: the parse runs in a worker thread, never on the server's event loop, so health
    answers while a 32 MiB body's parse is in progress (#164). The spy parses once `go` is
    set, then holds its call open (GIL released) until `hold` is: health is asked just after
    `go`, and answered before the parse call returns, which the loop couldn't do if it ran the
    parse. The scan itself holds the GIL, so it may stall the loop for one scan (§2.4); health
    is likely asked during the scan, and answers once it ends, within `WAIT_S`."""
    big = _big_body()
    assert BIG_BYTES - 2 <= len(big) <= BIG_BYTES
    _script_ok(fake_ollama)
    fake_ollama.script("GET", "/api/version", VERSION_OK)
    go, hold = threading.Event(), threading.Event()
    spy = Spy(gate=go, hold=hold)
    monkeypatch.setattr(proxy, "parse_body", spy)
    gate, _ = ready_gate()
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=LIMITS)
    sent = _in_background(_post, car, "/api/chat", big, "n10-big")
    try:
        assert spy.started.wait(WAIT_S * 2)
        asked = time.perf_counter()
        go.set()
        health = httpx.get(car.url + "/seriatim/health", timeout=WAIT_S)
        answered = time.perf_counter()
        assert (health.status_code, health.content) == (200, b'{"status":"ok"}')
        assert answered - asked < WAIT_S
        assert not spy.ended.is_set() and not sent.done()  # the parse call hasn't returned
    finally:
        go.set()
        hold.set()
    resp = sent.result(WAIT_S * 2)
    assert (resp.status_code, resp.content) == (200, OK)
    assert len(spy.times) == 1  # one parse, of the request's own body
    assert spy.threads and car.server.thread.ident not in spy.threads  # a worker thread
    (req,) = [r for r in fake_ollama.requests if r.raw_path == b"/api/chat"]  # and the probe
    assert req.body == big


class Blocked:
    """Wraps `proxy.parse_body`: waits, with the GIL released, until the test lets it go."""

    def __init__(self) -> None:
        self.go = threading.Event()
        self.started = threading.Event()
        self.done = threading.Event()

    def __call__(self, body: bytes):
        self.started.set()
        self.go.wait(WAIT_S * 2)
        try:
            return parse_body(body)
        finally:
            self.done.set()


@pytest.mark.td("N10")
def test_n10_the_hold_limit_never_waits_for_the_parse_thread(
    fake_ollama, sidecar, monkeypatch, capsys
):
    """§3 step 2, `abandon_on_cancel`: the hold limit ends the request at once, while the parse
    thread is still running; the thread finishes on its own later."""
    _script_ok(fake_ollama)
    blocked = Blocked()
    monkeypatch.setattr(proxy, "parse_body", blocked)
    gate, _ = ready_gate(max_hold_s=0.2)
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=LIMITS)
    log = Log(capsys)
    try:
        resp = _post(car, "/api/chat", WITHIN, "n10-abandon")
        assert not blocked.done.is_set()  # answered while the parse was still running
    finally:
        blocked.go.set()
    assert resp.status_code == 504
    assert resp.json()["error_code"] == "LOCK_HOLD_EXCEEDED"
    assert blocked.started.is_set() and blocked.done.wait(WAIT_S)
    assert fake_ollama.requests == []
    assert all_free(gate)
    line = log.line("n10-abandon")
    assert (line["outcome"], line["slot_end"]) == ("hold_exceeded", "free")
    _assert_model_after_client(line, None)


@pytest.mark.td("N10")
def test_n10_a_hold_limit_shorter_than_the_parse_ends_the_request(
    fake_ollama, sidecar, monkeypatch, capsys
):
    """A hold limit that falls during the parse ends the request as `LOCK_HOLD_EXCEEDED` at
    the first await after it: the GIL-holding parse stalls the loop until then (§2.4). Nothing
    is sent, so the slot is freed with no drain. The request's own body is small, so its
    upload takes no part of the hold; the spy parses the 32 MiB body first."""
    big = _big_body()
    parse_body(big)  # a warm-up, so the timed parse is like the spy's
    start = time.perf_counter()
    parse_body(big)
    hold_s = (time.perf_counter() - start) / 4
    _script_ok(fake_ollama)
    spy = Spy(first=big)
    monkeypatch.setattr(proxy, "parse_body", spy)
    gate, _ = ready_gate(max_hold_s=hold_s)
    car = sidecar(fake_ollama.url, gate=gate, num_ctx_limits=LIMITS)
    log = Log(capsys)
    resp = _post(car, "/api/chat", WITHIN, "n10-hold")
    answered = time.perf_counter()
    assert resp.status_code == 504
    assert resp.json()["error_code"] == "LOCK_HOLD_EXCEEDED"
    assert resp.headers.get_list("x-seriatim-gate") == ["acquired"]
    assert spy.started.is_set()
    assert spy.ended.wait(WAIT_S * 2)  # the abandoned parse finishes on its own
    ((began, ended),) = spy.times
    parse_s = ended - began  # this run's own parse, timed by the spy
    # The loop could not act on the deadline until the scan had (nearly) ended.
    assert answered - began > parse_s / 2, (answered - began, parse_s)
    assert fake_ollama.requests == []
    assert all_free(gate)
    line = log.line("n10-hold")
    assert (line["outcome"], line["status"], line["slot_end"]) == ("hold_exceeded", 504, "free")
    _assert_model_after_client(line, None)  # the abandoned parse's result is never used
