"""`usage.py`: what is read from the end of Ollama's answer (TD-slice-4d §2.5). The counts, the
terminal record and the in-stream error parts of MN7, MN8 and MN15; counting them into the
metrics is the next part of the slice."""

from __future__ import annotations

import json

import httpx
import pytest

from seriatim_node import usage
from seriatim_node.usage import LINE_LIMIT, SMALL_LINE, Budget, Counts, Tail

CHAT = b"/api/chat"
V1 = b"/v1/chat/completions"
RESPONSES = b"/v1/responses"
DONE = b'{"done":true,"prompt_eval_count":3,"eval_count":5,"load_duration":500000000}\n'


def fed(*chunks: bytes, event_stream: bool = False, budget: Budget | None = None) -> Tail:
    tail = Tail(budget or Budget(), event_stream=event_stream)
    for chunk in chunks:
        tail.feed(chunk)
    tail.finish()
    return tail


def long_record(size: int, **extra: object) -> bytes:
    """One JSON line of exactly `size` bytes."""
    empty = len(json.dumps({"pad": "", **extra}))
    line = json.dumps({"pad": "x" * (size - empty), **extra}).encode()
    assert len(line) == size
    return line


@pytest.mark.td("MN7", "MN8")
def test_the_native_counts_are_the_final_records_however_the_chunks_fall() -> None:
    body = b'{"done":false,"prompt_eval_count":99}\n' + DONE
    for tail in (fed(body), fed(*(body[i : i + 1] for i in range(len(body))))):
        reading = tail.end().read(CHAT)
        assert reading.counts == Counts(3, 5, 500_000_000, False)
        assert (reading.verdict, reading.unobserved, tail.failed) == ("ok", False, False)


@pytest.mark.td("MN8")
def test_an_explicit_load_is_told_from_its_done_reason() -> None:
    reading = fed(b'{"done":true,"done_reason":"load"}').end().read(b"/api/generate")
    assert reading.counts == Counts(explicit_load=True)


@pytest.mark.td("MN7")
def test_a_count_in_model_text_or_tool_arguments_is_not_read() -> None:
    body = json.dumps(
        {
            "done": True,
            "message": {
                "content": '"eval_count": 9',
                "tool_calls": [{"function": {"arguments": {"eval_count": 9}}}],
            },
        }
    ).encode()
    assert fed(body).end().read(CHAT).counts == Counts()


@pytest.mark.td("MN7")
@pytest.mark.parametrize("value", [-1, True, 1.5, "3", None, 1 << 63])
def test_only_a_non_negative_integer_counts(value: object) -> None:
    body = json.dumps({"done": True, "eval_count": value, "prompt_eval_count": 0}).encode()
    assert fed(body).end().read(CHAT).counts == Counts(prompt=0)


@pytest.mark.td("MN7")
def test_v1_usage_is_read_from_a_whole_answer_and_from_the_line_before_done() -> None:
    usage_doc = b'{"usage":{"prompt_tokens":4,"completion_tokens":6},"eval_count":9}'
    assert fed(usage_doc).end().read(V1).counts == Counts(4, 6)
    stream = b'data: {"choices":[]}\n\ndata: ' + usage_doc + b"\r\n\r\ndata: [DONE]\n\n"
    reading = fed(stream, event_stream=True).end().read(V1)
    assert (reading.counts, reading.verdict) == (Counts(4, 6), "ok")
    pinged = b"data: " + usage_doc + b"\n\n: ping\n\ndata: [DONE]\n\n"
    assert fed(pinged, event_stream=True).end().read(V1).counts == Counts(4, 6)
    assert fed(b'{"usage":7}').end().read(V1).counts == Counts()


@pytest.mark.td("MN15")
@pytest.mark.parametrize(
    ("path", "body", "stream", "verdict"),
    [
        (CHAT, b'{"done":false}\n', False, "failed"),
        (b"/api/generate", b'{"done":1}\n', False, "failed"),
        (CHAT, b"not json\n", False, "failed"),
        (CHAT, b"[1]\n", False, "failed"),
        (CHAT, b"", False, "failed"),
        (b"/api/pull", b'{"status":"success"}\n', False, "ok"),
        (b"/api/push", b'{"status":"pushing"}\n', False, "failed"),
        (b"/api/create", b'{"done":true}\n', False, "failed"),
        (V1, b'data: {"choices":[]}\n\n', True, "failed"),
        (b"/v1/completions", b"data: [DONE]\n\n", True, "ok"),
        (V1, b'{"choices":[]}', False, "ok"),
        (b"/v1/embeddings", b"data: x\n\n", True, "ok"),
        (b"/api/embed", b"{}", False, "ok"),
        (RESPONSES, b"event: response.completed\ndata: {}\n\n", True, "ok"),
        (RESPONSES, b"event: response.completed\n\n", True, "failed"),
        (RESPONSES, b"data: {}\n\nevent: response.completed\n\n", True, "failed"),
        (RESPONSES, b"event: response.created\ndata: {}\n\n", True, "failed"),
        (RESPONSES, b'{"status":"completed"}', False, "ok"),
        # a terminal event counts only as a whole frame, ended by a blank line
        (RESPONSES, b"event: response.completed\r\ndata: {}\r\n\r\n", True, "ok"),
        (RESPONSES, b"event: response.completed\n\ndata: {}\n\n", True, "failed"),
        (RESPONSES, b"event: response.completed\ndata: {\n\n", True, "failed"),
        (RESPONSES, b"event: response.completed\ndata: {}\n", True, "failed"),
        (RESPONSES, b"event: response.completed\ndata: {}\ndata: {}\n\n", True, "failed"),
        (RESPONSES, b"data: {\nevent: response.completed\ndata: {}\n\n", True, "failed"),
        (RESPONSES, b"event: response.completed\ndata: {\n{}\n\n", True, "failed"),
        (
            RESPONSES,
            b"event: response.completed\ndata: {\n" + b"x" * (LINE_LIMIT + 1) + b"\n\n",
            True,
            "failed",
        ),
        (
            RESPONSES,
            b"event: response.completed\nevent: " + b"x" * LINE_LIMIT + b"\ndata: {}\n\n",
            True,
            "failed",
        ),
        (V1, b"data: [DONE]\n", True, "failed"),
        (V1, b"data: [DONE]", True, "failed"),
        (V1, b"data: {}\ndata: [DONE]\n\n", True, "failed"),
        (V1, b"data: [DONE]\n\n\n", True, "ok"),
        # CR, LF and CR LF each end a line, so a blank line among them is not lost
        (RESPONSES, b"event: response.completed\r\r\ndata: {}\n\n", True, "failed"),
        (RESPONSES, b"event: response.completed\rdata: {}\r\r", True, "ok"),
        # the data record before the sentinel must parse; none, or no data line, is allowed
        (V1, b"data: {\n\ndata: [DONE]\n\n", True, "failed"),
        (V1, b"data: [1]\n\ndata: [DONE]\n\n", True, "failed"),
        (V1, b": ping\n\ndata: [DONE]\n\n", True, "ok"),
        # no other line between a data record and the sentinel hides it
        (V1, b"data: {\n\n: ping\n\ndata: [DONE]\n\n", True, "failed"),
        (V1, b"data: {\nid: 5\n\ndata: [DONE]\n\n", True, "failed"),
        (V1, b"data: [1]\nretry: 5\n\ndata: [DONE]\n\n", True, "failed"),
        (V1, b"data: " + b"x" * LINE_LIMIT + b"\n\n: ping\n\ndata: [DONE]\n\n", True, "unknown"),
        (V1, b"data: [DONE]\n\n: ping\n\n", True, "failed"),
        (V1, b"data: " + b"x" * LINE_LIMIT + b"\n\ndata: [DONE]\n\n", True, "unknown"),
        (V1, b"data: " + b"x" * LINE_LIMIT + b"\n\ndata: [DONE]\n", True, "failed"),
    ],
)
def test_each_routes_terminal_record(path: bytes, body: bytes, stream: bool, verdict: str) -> None:
    assert fed(body, event_stream=stream).end().read(path).verdict == verdict


@pytest.mark.td("MN15")
@pytest.mark.parametrize(
    ("body", "verdict"),
    [
        (b"event: response.completed\r\r\ndata: {}\n\n", "failed"),
        (b"event: response.completed\r\ndata: {}\r\n\r\n", "ok"),
    ],
)
def test_line_endings_split_across_chunks_are_read_the_same(body: bytes, verdict: str) -> None:
    chunks = [piece for i in range(len(body)) for piece in (body[i : i + 1], b"")]
    assert fed(*chunks, event_stream=True).end().read(RESPONSES).verdict == verdict


@pytest.mark.td("MN7")
@pytest.mark.parametrize(
    ("path", "body", "stream"),
    [
        (V1, b'data: {"usage":{"prompt_tokens":5}}\n\n', True),
        (CHAT, b'{"done":false,"eval_count":5}\n', False),
    ],
)
def test_an_answer_without_its_terminal_record_counts_nothing(
    path: bytes, body: bytes, stream: bool
) -> None:
    reading = fed(body, event_stream=stream).end().read(path)
    assert (reading.verdict, reading.counts) == ("failed", Counts())


@pytest.mark.td("MN7", "MN15")
def test_a_budget_drop_before_the_terminal_record_keeps_its_counts() -> None:
    tail = fed(long_record(SMALL_LINE + 1) + b"\n" + DONE, budget=Budget(0))
    reading = tail.end().read(CHAT)
    assert (reading.verdict, reading.counts.completion) == ("unknown", 5)


@pytest.mark.td("MN15")
@pytest.mark.parametrize(
    ("body", "stream", "failed"),
    [
        (b'{"error":"boom"}\n{"done":true}\n{"a":1}\n', False, True),
        (b'{"error":"boom"}', False, True),
        (b'{"error":null,"done":true}\n', False, False),
        (b'{"message":{"error":"text"},"done":true}\n', False, False),
        (b'"error" is not JSON\n', False, False),
        (b'data: {"error":{"message":"x"}}\n\n', True, True),
        (b"event: response.failed\ndata: {}\n\n", True, True),
        (b"event: response.failed\n\n", False, False),
    ],
)
def test_an_in_stream_error_is_seen_on_any_line(body: bytes, stream: bool, failed: bool) -> None:
    assert fed(body, event_stream=stream).failed is failed


@pytest.mark.td("MN15")
def test_a_long_error_line_is_left_for_a_worker_and_holds_its_share() -> None:
    budget = Budget()
    start = budget.free
    line = long_record(SMALL_LINE + 1, error="boom")
    tail = fed(line + b"\n", budget=budget)
    (pending,) = tail.take_pending()
    assert not tail.failed and tail.take_pending() == []
    tail.close()
    assert budget.free == start - len(line)  # the parse still holds it
    assert pending.has_error()
    pending.release()
    assert budget.free == start


@pytest.mark.td("MN15")
def test_a_short_error_line_is_checked_where_it_arrives() -> None:
    tail = fed(long_record(SMALL_LINE, error="boom"))
    assert tail.failed and tail.take_pending() == [] and not tail.end().large()


@pytest.mark.td("MN7")
def test_a_final_line_over_the_cap_is_unobserved_and_no_earlier_line_stands_in() -> None:
    budget = Budget()
    start = budget.free
    chunks = [DONE, b"x" * LINE_LIMIT, b"x", b"more\n"]
    tail = fed(*chunks, budget=budget)
    reading = tail.end().read(CHAT)
    assert (reading.counts, reading.unobserved, reading.verdict) == (Counts(), True, "unknown")
    assert not tail.budget_dropped and budget.free == start
    assert fed(*chunks).end().read(b"/api/embeddings").unobserved is False


@pytest.mark.td("MN7")
def test_a_final_line_at_the_cap_is_read() -> None:
    tail = fed(long_record(LINE_LIMIT, done=True, eval_count=2) + b"\n")
    assert tail.end().large()
    reading = tail.end().read(CHAT)
    assert (reading.counts.completion, reading.unobserved, reading.verdict) == (2, False, "ok")


@pytest.mark.td("MN15")
def test_a_line_the_budget_cannot_hold_leaves_the_answer_unknown() -> None:
    line = long_record(SMALL_LINE + 10, done=True)
    budget = Budget(len(line) - 1)
    tail = fed(line[:SMALL_LINE], line[SMALL_LINE:] + b"\n" + DONE, budget=budget)
    assert tail.budget_dropped and budget.free == len(line) - 1
    reading = tail.end().read(CHAT)
    assert (reading.verdict, reading.unobserved) == ("unknown", False)
    assert fed(line, budget=Budget(0)).end().read(CHAT).unobserved
    assert fed(line, budget=Budget(len(line))).end().read(CHAT).verdict == "ok"


@pytest.mark.td("MN15")
def test_a_dropped_data_line_still_follows_its_event_and_a_dropped_one_is_not_done() -> None:
    long = b"data: " + b"x" * LINE_LIMIT
    completed = b"event: response.completed\n" + long + b"\n\n"
    assert fed(completed, event_stream=True).end().read(RESPONSES).verdict == "ok"
    assert fed(long, event_stream=True).end().read(V1).verdict == "failed"
    over_budget = b"event: response.completed\ndata: " + b"x" * SMALL_LINE + b"\n\n"
    assert fed(over_budget, event_stream=True, budget=Budget(0)).end().read(RESPONSES).verdict == (
        "unknown"
    )


def test_lines_that_fall_out_of_the_last_two_give_their_share_back() -> None:
    budget = Budget()
    start = budget.free
    line = long_record(SMALL_LINE + 1) + b"\n"
    tail = fed(line, line, line, budget=budget)
    assert budget.free == start - 2 * (len(line) - 1)
    tail.close()
    assert budget.free == start
    partial = Tail(budget, event_stream=False)
    partial.feed(line[:-1])
    partial.close()  # an aborted answer
    assert budget.free == start


def test_an_end_taken_before_close_reads_the_same_and_keeps_its_share() -> None:
    budget = Budget()
    start = budget.free
    line = long_record(SMALL_LINE + 1, done=True, eval_count=2)
    tail = fed(line, budget=budget)
    end = tail.end()
    tail.close()  # the request was cancelled while a worker still has the answer's end
    assert budget.free == start - len(line)
    reading = end.read(CHAT)
    assert (reading.verdict, reading.counts.completion) == ("ok", 2)
    end.release()
    assert budget.free == start


def test_a_long_blank_line_and_a_closed_pending_line_give_their_share_back() -> None:
    budget = Budget()
    start = budget.free
    blank = fed(b"\r" * (SMALL_LINE + 1) + b"\n", budget=budget)
    assert budget.free == start and not blank.end().large()
    tail = fed(long_record(SMALL_LINE + 1, error="x"), budget=budget)
    tail.close()  # nobody took the pending line
    assert budget.free == start


@pytest.mark.td("MN7")
@pytest.mark.parametrize(
    ("status", "headers", "made"),
    [
        (200, {"Content-Type": "application/json; charset=utf-8"}, True),
        (299, {"Content-Type": "application/x-ndjson"}, True),
        (200, {"Content-Type": "Text/Event-Stream"}, True),
        (199, {"Content-Type": "application/json"}, False),
        (300, {"Content-Type": "application/json"}, False),
        (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, False),
        (200, {"Content-Type": "text/plain"}, False),
        (200, {}, False),
    ],
)
def test_which_answers_are_read(status: int, headers: dict[str, str], made: bool) -> None:
    tail = usage.tail_for(status, httpx.Headers(headers), Budget())
    assert (tail is not None) is made
    if tail is not None:
        tail.feed(b'data: {"error":"x"}\n')
        assert tail.failed is usage.event_stream(httpx.Headers(headers))
