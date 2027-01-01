"""The sidecar's results, per-model families and latency (SPEC REQ-67; TD-slice-4d §2.3 to
§2.5): MX3, MX8, MN6 to MN10, MN14 and MN15 through a running sidecar, reading the app's
registry as the writer renders it."""

from __future__ import annotations

import asyncio
import contextlib
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from harness import (
    FakeOllama,
    Hold,
    Sidecar,
    abort_body,
    closed_port,
    raw_connect,
    read_response,
    ready_gate,
    reset_after,
    status,
    wait_for,
)
from uvicorn.protocols.http.h11_impl import RequestResponseCycle

from seriatim_node import metrics, proxy
from seriatim_node.auth import new_key
from seriatim_node.observe import Record, Results
from seriatim_node.usage import Line

CHAT = "/api/chat"
BODY = b'{"model":"m","messages":[]}'
JSON = b"application/json"
NDJSON = b"application/x-ndjson"
SSE = b"text/event-stream"
DONE = b'{"done":true,"prompt_eval_count":7,"eval_count":11,"load_duration":500000000}\n'
Start = Callable[..., Sidecar]


def answer(body: bytes, media: bytes = NDJSON, code: int = 200, *extra: Any) -> Any:
    return status(code, body, [(b"content-type", media), *extra])


def counts(app: Any, family: str) -> dict[str, float]:
    """The family's series that are not 0, keyed by their label values joined with a space."""
    out = {}
    for row in app.metrics.render([]).decode().splitlines():
        series, _, value = row.rpartition(" ")
        if series.startswith(f"seriatim_node_{family}{{") and float(value):
            out[" ".join(re.findall(r'="([^"]*)"', series))] = float(value)
    return out


def ended(app: Any, requests: int) -> None:
    wait_for(lambda: sum(counts(app, "requests_total").values()) == requests)


@pytest.fixture
def start(fake_ollama: FakeOllama, sidecar: Start, tmp_path: Path) -> Start:
    def run(**kwargs: Any) -> Sidecar:
        if kwargs.pop("write", True):
            kwargs["metrics_textfile_dir"] = tmp_path
        kwargs.setdefault("gate", ready_gate()[0])
        return sidecar(kwargs.pop("url", fake_ollama.url), **kwargs)

    return run


def post(sc: Sidecar, path: str = CHAT, body: bytes = BODY, requests: int = 1) -> bytes:
    with httpx.Client(base_url=sc.url) as client:
        for _ in range(requests):
            content = client.post(path, content=body).content
    ended(sc.app, requests)
    return content


def results(sc: Sidecar) -> dict[str, float]:
    return counts(sc.app, "request_results_total")


@pytest.mark.td("MN6", "MN7", "MN8", "MN9", "MN15")
def test_a_good_answer_names_its_model_and_counts_its_usage(
    fake_ollama: FakeOllama, start: Start
) -> None:
    fake_ollama.script("POST", CHAT, answer(DONE))
    sc = start()
    assert post(sc) == DONE
    assert results(sc) == {"gated ok": 1}
    assert counts(  # quality-ok: label values #40
        sc.app, "model_requests_total"
    ) == {"m:latest 2xx": 1}
    assert counts(  # quality-ok: label values #40
        sc.app, "model_tokens_total"
    ) == {"m:latest prompt": 7, "m:latest completion": 11}
    assert counts(sc.app, "model_loads_total") == {"m:latest": 1}
    assert counts(sc.app, "model_load_seconds_count") == {"m:latest": 1}
    for family in ("request_duration_seconds_count", "time_to_first_byte_seconds_count"):
        assert counts(sc.app, family) == {"gated m:latest": 1}  # quality-ok: label values #40


@pytest.mark.td("MN8")
def test_a_load_just_under_the_threshold_is_not_one(fake_ollama: FakeOllama, start: Start) -> None:
    fake_ollama.script("POST", CHAT, answer(DONE.replace(b"500000000", b"499999999")))
    sc = start()
    post(sc)
    assert counts(sc.app, "model_loads_total") == {}


@pytest.mark.td("MN8")
@pytest.mark.parametrize(("listed", "loads"), [(b'[{"name":"m:latest"}]', 0), (b"[]", 1)])
def test_an_explicit_load_counts_only_for_an_unlisted_model(
    fake_ollama: FakeOllama, start: Start, listed: bytes, loads: int
) -> None:
    fake_ollama.script("GET", "/api/ps", status(200, b'{"models":' + listed + b"}"))
    fake_ollama.script("POST", CHAT, answer(b'{"done":true,"done_reason":"load"}\n'))
    sc = start()
    wait_for(lambda: sc.app.sources.listed() is not None)
    post(sc)
    assert sum(counts(sc.app, "model_loads_total").values()) == loads
    assert counts(sc.app, "model_load_seconds_count") == {}


ERROR = b'{"error":"boom"}\n'
STOP = b"data: [DONE]\n\n"
EVENT = b"event: response.completed\ndata: {}\n\n"
CASES = [
    (CHAT, NDJSON, 200, b'{"done":false}\n', "failed"),
    (CHAT, NDJSON, 200, ERROR + DONE, "failed"),
    (CHAT, NDJSON, 200, b'{"done":true,"error":null}\n', "ok"),
    (CHAT, NDJSON, 200, b'{"done":false,"error":null}\n', "failed"),
    (CHAT, NDJSON, 200, b"not json\n", "failed"),
    (CHAT, NDJSON, 500, b"{}", "failed"),
    (CHAT, NDJSON, 404, b"{}", None),
    (CHAT, b"text/plain", 200, DONE, "unknown"),
    ("/api/pull", NDJSON, 200, b'{"status":"success"}\n', "ok"),
    ("/api/pull", NDJSON, 200, b'{"status":"pulling"}\n', "failed"),
    ("/api/create", NDJSON, 200, ERROR, "failed"),
    ("/v1/chat/completions", SSE, 200, b"data: {}\n\n" + STOP, "ok"),
    ("/v1/chat/completions", SSE, 200, b"data: {}\n\n", "failed"),
    ("/v1/responses", SSE, 200, EVENT, "ok"),
    ("/v1/responses", SSE, 200, b"event: response.failed\ndata: {}\n\n", "failed"),
]


@pytest.mark.td("MN15")
@pytest.mark.parametrize(("path", "media", "code", "body", "result"), CASES)
def test_how_each_answer_counts(
    fake_ollama: FakeOllama,
    start: Start,
    path: str,
    media: bytes,
    code: int,
    body: bytes,
    result: str | None,
) -> None:
    fake_ollama.script("POST", path, answer(body, media, code))
    sc = start()
    assert post(sc, path) == body
    kind = "ungated" if path == "/api/pull" else "gated"
    assert results(sc) == ({} if result is None else {f"{kind} {result}": 1})


@pytest.mark.td("MN6")
def test_a_name_ollama_has_not_vouched_for_is_other(fake_ollama: FakeOllama, start: Start) -> None:
    fake_ollama.script("POST", CHAT, answer(b'{"done":false}\n'))
    fake_ollama.script("POST", "/api/generate", status(404, b"{}"))
    sc = start()
    post(sc)
    with httpx.Client(base_url=sc.url) as client:
        client.post("/api/generate", content=b'{"model":"invented"}')
    ended(sc.app, 2)
    assert counts(sc.app, "model_requests_total") == {"other 2xx": 1, "other 4xx": 1}
    assert counts(sc.app, "request_duration_seconds_count") == {"gated other": 2}


@pytest.mark.td("MN7", "MN15")
def test_a_final_line_over_the_cap_is_unobserved_and_not_failed(
    fake_ollama: FakeOllama, start: Start
) -> None:
    body = b'{"done":true,"eval_count":3,"x":"' + b"a" * (4 * 1024 * 1024) + b'"}\n'
    fake_ollama.script("POST", CHAT, answer(body))
    sc = start()
    assert post(sc) == body
    assert results(sc) == {"gated unknown": 1}  # quality-ok: label values #40
    assert counts(sc.app, "model_usage_unobserved_total") == {"other": 1}
    assert counts(sc.app, "model_tokens_total") == {}


@pytest.mark.td("MN7")
def test_v1_usage_counts_and_text_inside_the_answer_does_not(
    fake_ollama: FakeOllama, start: Start
) -> None:
    body = (
        b'{"choices":[{"message":{"content":"\\"usage\\":{}","usage":{"prompt_tokens":99}}}],'
        b'"usage":{"prompt_tokens":2,"completion_tokens":5}}'
    )
    fake_ollama.script("POST", "/v1/chat/completions", answer(body, JSON))
    sc = start()
    post(sc, "/v1/chat/completions")
    assert counts(  # quality-ok: label values #40
        sc.app, "model_tokens_total"
    ) == {"m:latest prompt": 2, "m:latest completion": 5}


@pytest.mark.td("MN15")
def test_long_records_are_parsed_off_the_loop_and_still_count(
    fake_ollama: FakeOllama, start: Start
) -> None:
    padding = b'"x":"' + b"a" * (100 * 1024) + b'"'
    fake_ollama.script("POST", CHAT, answer(b'{"done":true,"eval_count":3,' + padding + b"}\n"))
    error = b'{"error":"boom",' + padding + b"}\n"
    fake_ollama.script("POST", "/api/generate", answer(error + DONE))
    sc = start()
    post(sc)
    with httpx.Client(base_url=sc.url) as client:
        client.post("/api/generate", content=BODY)
    ended(sc.app, 2)
    wait_for(lambda: sum(results(sc).values()) == 2)
    assert results(sc) == {"gated ok": 1, "gated failed": 1}  # quality-ok: label values #40
    tokens = counts(sc.app, "model_tokens_total")
    assert tokens["m:latest completion"] == 14
    wait_for(lambda: sc.app.proxy.budget.free == 32 * 1024 * 1024)


@pytest.mark.td("MN15")
def test_with_the_budget_used_up_a_long_line_makes_the_answer_unknown(
    fake_ollama: FakeOllama, start: Start
) -> None:
    body = b'{"done":true,"x":"' + b"a" * (100 * 1024) + b'"}\n'
    fake_ollama.script("POST", CHAT, answer(body))
    sc = start()
    sc.app.proxy.budget.free = 0
    assert post(sc) == body
    assert results(sc) == {"gated unknown": 1}  # quality-ok: label values #40
    assert sc.app.proxy.budget.free == 0


@pytest.mark.td("MN9", "MN15")
def test_a_failed_connect_is_timed_and_failed_and_a_refusal_is_neither(start: Start) -> None:
    sc = start(url=f"http://127.0.0.1:{closed_port()}")
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 502
        assert client.post(CHAT, content=b"x" * 10).status_code in (400, 502)
    ended(sc.app, 2)
    assert results(sc) == {"gated failed": 2}  # quality-ok: label values #40
    assert counts(sc.app, "time_to_first_byte_seconds_count") == {}
    assert counts(sc.app, "request_duration_seconds_count") == {"gated other": 2}

    sc = start(gate=None)  # a new gate is starting: a deliberate refusal
    with httpx.Client(base_url=sc.url) as client:
        # No body: an unread one can reset the connection on Windows (#122).
        assert client.post(CHAT, content=b"").status_code == 503
    ended(sc.app, 1)
    assert results(sc) == {}
    assert counts(sc.app, "request_duration_seconds_count") == {}
    assert counts(sc.app, "model_requests_total") == {"other 5xx": 1}


@pytest.mark.td("MN10")
def test_with_no_directory_no_answer_is_read(
    fake_ollama: FakeOllama, start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[object] = []
    monkeypatch.setattr(proxy, "tail_for", lambda *args: made.append(args))
    fake_ollama.script("POST", CHAT, answer(DONE))
    sc = start(write=False)
    assert post(sc) == DONE
    assert made == []


@pytest.mark.td("MN14", "MN6")
def test_a_full_known_set_takes_no_new_name(fake_ollama: FakeOllama, start: Start) -> None:
    fake_ollama.script("POST", CHAT, answer(DONE))
    sc = start()
    for index in range(metrics.LABEL_LIMIT):
        sc.app.metrics.known.add(f"n{index}:latest")
    post(sc)
    assert counts(sc.app, "model_requests_total") == {"other 2xx": 1}
    assert counts(  # quality-ok: label values #40
        sc.app, "model_tokens_total"
    ) == {"other prompt": 7, "other completion": 11}


@pytest.mark.td("MX3", "MX8")
def test_the_families_and_no_private_value(fake_ollama: FakeOllama, start: Start) -> None:
    key = new_key()
    fake_ollama.script("POST", CHAT, answer(DONE))
    sc = start(keys=[("planted-client", "infer", key)])
    with httpx.Client(base_url=sc.url, headers={"authorization": f"Bearer {key}"}) as client:
        client.post(CHAT, content=b'{"model":"m","messages":[{"content":"planted-prompt"}]}')
    ended(sc.app, 1)
    text = sc.app.metrics.render(sc.app.sources.gauges()).decode()
    for private in ("planted", "127.0.0.1", "/api/chat"):
        assert private not in text
    assert key not in text
    families = set(re.findall(r"^# TYPE seriatim_node_(\S+) (?:counter|histogram)$", text, re.M))
    assert families == {
        "admissions_total",
        "requests_total",
        "request_results_total",
        "errors_total",
        "drains_total",
        "model_requests_total",
        "model_tokens_total",
        "model_loads_total",
        "model_usage_unobserved_total",
        "hold_seconds",
        "request_duration_seconds",
        "time_to_first_byte_seconds",
        "model_load_seconds",
    }


@pytest.mark.td("MN15")
@pytest.mark.parametrize(("failed", "result"), [(True, "failed"), (False, "unknown")])
def test_at_shutdown_a_waiting_result_is_counted_from_what_is_known(
    failed: bool, result: str
) -> None:
    registry = metrics.node_registry("")
    held = threading.Event()

    async def main() -> None:
        owner = Results(registry)
        record = Record(owner)
        record.kind, record.countable = "gated", True
        record.parse(lambda: held.wait(10), lambda _: None)
        try:
            record.close()
            if failed:
                record.failed = True
            owner.flush()
            owner.flush()
        finally:
            held.set()
        await anyio.sleep(0.05)

    anyio.run(main)
    rows = registry.render([]).decode()
    assert (
        f'request_results_total{{kind="gated",result="{result}"}} 1'  # quality-ok: label values #40
        in rows
    )


CUT = [(b"content-type", NDJSON)]


@pytest.mark.td("MN6", "MN8", "MN15")
def test_a_stream_cut_after_its_200_is_failed_and_vouches_for_nothing(
    fake_ollama: FakeOllama, start: Start
) -> None:
    fake_ollama.script("POST", CHAT, reset_after(CUT, b'{"done":false,"eval_count":3}\n'))
    sc = start()
    with httpx.Client(base_url=sc.url) as client, pytest.raises(httpx.HTTPError):
        client.post(CHAT, content=BODY)
    ended(sc.app, 1)
    assert results(sc) == {"gated failed": 1}  # quality-ok: label values #40
    assert counts(sc.app, "model_requests_total") == {"other 2xx": 1}
    assert counts(sc.app, "model_tokens_total") == {}


@pytest.mark.td("MN15")
def test_an_ollama_4xx_cut_short_is_failed(fake_ollama: FakeOllama, start: Start) -> None:
    fake_ollama.script("POST", CHAT, abort_body(b"{", 100))
    sc = start()
    with httpx.Client(base_url=sc.url) as client, pytest.raises(httpx.HTTPError):
        client.post(CHAT, content=BODY)
    ended(sc.app, 1)
    assert results(sc) == {"gated failed": 1}  # quality-ok: label values #40


@pytest.mark.td("MN15")
def test_a_hold_limit_abort_is_failed(fake_ollama: FakeOllama, start: Start) -> None:
    hold = Hold()
    fake_ollama.script("POST", CHAT, hold)
    sc = start(gate=ready_gate(max_hold_s=0.3)[0])
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 504
    ended(sc.app, 1)
    assert results(sc) == {"gated failed": 1}  # quality-ok: label values #40
    hold.release_all()


@pytest.mark.td("MN15")
@pytest.mark.parametrize(
    ("first", "expected"), [(ERROR, {"gated failed": 1}), (b'{"done":false}\n', {})]
)
def test_a_client_that_leaves_keeps_a_failure_already_seen(
    fake_ollama: FakeOllama, start: Start, first: bytes, expected: dict[str, int]
) -> None:
    hold = Hold(headers=CUT, first=first)
    fake_ollama.script("POST", CHAT, hold)
    sc = start()
    with raw_connect(sc.port) as sock:  # closed on leaving: the client goes
        sock.sendall(
            b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s"
            % (len(BODY), BODY)
        )
        got = b""
        while first.strip() not in got:
            chunk = sock.recv(4096)
            assert chunk, got  # closed before the marker: fail, not spin
            got += chunk
    ended(sc.app, 1)
    assert results(sc) == expected
    hold.release_all()


@pytest.mark.td("MN15")
def test_a_content_coded_answer_is_unknown(fake_ollama: FakeOllama, start: Start) -> None:
    coded = answer(DONE, NDJSON, 200, (b"content-encoding", b"x-none"))
    fake_ollama.script("POST", CHAT, coded)
    sc = start()
    with httpx.Client(base_url=sc.url) as client:
        with client.stream("POST", CHAT, content=BODY) as response:
            assert b"".join(response.iter_raw()) == DONE
    ended(sc.app, 1)
    assert results(sc) == {"gated unknown": 1}  # quality-ok: label values #40


@pytest.mark.td("MN6", "MN15")
def test_an_auth_refusal_is_other_and_an_ungated_request_has_no_model_count(
    fake_ollama: FakeOllama, start: Start
) -> None:
    key = new_key()
    fake_ollama.script("GET", "/api/tags", status(200, b"{}"))
    sc = start(keys=[("client", "infer", key)])
    with httpx.Client(base_url=sc.url) as client:
        # No body: an unread one can reset the connection on Windows (#122).
        assert client.post(CHAT, content=b"").status_code == 401
        client.get("/api/tags", headers={"authorization": f"Bearer {key}"})
    ended(sc.app, 2)
    assert counts(sc.app, "model_requests_total") == {"other 4xx": 1}
    assert results(sc) == {"ungated ok": 1}


@pytest.mark.td("MN15")
def test_shutdown_writes_a_waiting_result_into_the_last_file(
    fake_ollama: FakeOllama, start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = threading.Event()
    monkeypatch.setattr(Line, "has_error", lambda self: held.wait(10))
    padding = b'"x":"' + b"a" * (100 * 1024) + b'"'
    fake_ollama.script("POST", CHAT, answer(b'{"error":null,' + padding + b"}\n" + DONE))
    sc = start()
    post(sc)
    assert results(sc) == {}
    try:
        sc.server.stop()
        written = (tmp_path / metrics.NAME).read_text()
    finally:
        held.set()
    assert (
        'request_results_total{kind="gated",result="unknown"} 1'  # quality-ok: label values #40
        in written
    )


@pytest.mark.td("MN9")
def test_a_pool_timeout_is_failed_but_not_timed(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_connection(*args: object, **kwargs: object) -> None:
        raise httpx.PoolTimeout("no free connection")

    sc = start()
    monkeypatch.setattr(httpx.AsyncClient, "send", no_connection)
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 503
    ended(sc.app, 1)
    assert results(sc) == {"gated failed": 1}  # quality-ok: label values #40
    assert counts(sc.app, "request_duration_seconds_count") == {}


@pytest.mark.td("MN6")
def test_two_spellings_share_one_series_and_a_413_is_other(
    fake_ollama: FakeOllama, start: Start
) -> None:
    fake_ollama.script("POST", CHAT, answer(DONE))
    sc = start(max_body_bytes=1024)
    with httpx.Client(base_url=sc.url) as client:
        for name in (b"M", b"m:latest"):
            client.post(CHAT, content=b'{"model":"%s","messages":[]}' % name)
            wait_for(lambda: sc.gate.slots()[0].state == "free")
    sock = raw_connect(sc.port)  # the length alone is refused, so no body is sent
    sock.sendall(b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Length: 2048\r\n\r\n")
    assert read_response(sock).status == 413
    sock.close()
    ended(sc.app, 3)
    assert counts(  # quality-ok: label values #40
        sc.app, "model_requests_total"
    ) == {"m:latest 2xx": 2, "other 4xx": 1}


@pytest.mark.td("MX3")
def test_each_family_has_the_labels_of_the_table(fake_ollama: FakeOllama, start: Start) -> None:
    fake_ollama.script("GET", "/api/ps", status(200, b'{"models":[{"name":"m","size":1}]}'))
    fake_ollama.script("POST", CHAT, answer(DONE))
    sc = start()
    wait_for(lambda: sc.app.sources.listed() is not None)
    post(sc)
    text = sc.app.metrics.render(sc.app.sources.gauges()).decode()
    labels = {
        name: set(re.findall(r'(\w+)="', row)) - {"le"}
        for name, row in re.findall(r"^seriatim_node_(\w+)\{(.*)\} ", text, re.M)
    }
    assert labels["model_requests_total"] == {"model", "status"}
    assert labels["model_tokens_total"] == {"model", "direction"}
    assert labels["model_loads_total"] == {"model"}
    assert labels["request_results_total"] == {"kind", "result"}
    assert labels["request_duration_seconds_count"] == {"kind", "model"}
    assert labels["time_to_first_byte_seconds_count"] == {"kind", "model"}
    assert labels["model_load_seconds_count"] == {"model"}
    assert labels["model_resident"] == {"model"}
    assert labels["slots"] == {"state"}


LONG = b'"x":"' + b"a" * (100 * 1024) + b'"'


@pytest.mark.td("MN15")
@pytest.mark.parametrize(
    "body",
    [b'{"error":null,' + LONG + b"}\n" + DONE, b'{"done":true,' + LONG + b"}\n"],
    ids=["error-scan", "final-record"],
)
@pytest.mark.parametrize("claimed", [False, True], ids=["queued", "claimed"])
def test_a_parse_that_cannot_start_leaves_the_relay_whole(
    fake_ollama: FakeOllama,
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    claimed: bool,
) -> None:
    submit = ThreadPoolExecutor.submit
    queued: list[Callable[[], object]] = []
    taken: list[Future[object]] = []

    def full(pool: ThreadPoolExecutor, work: Any, /, *args: Any) -> Any:
        # `parse`'s closure, by what mutmut leaves unrenamed (it renames `parse`)
        found = (getattr(work, "__module__", ""), getattr(work, "__name__", ""))
        if found == (Record.__module__, "run"):
            if claimed:  # an idle worker takes it before the thread start fails
                taken.append(submit(pool, work, *args))
                time.sleep(0.2)
            else:
                queued.append(work)  # as a failed thread start leaves it
            raise RuntimeError("can't start new thread")
        return submit(pool, work, *args)

    fake_ollama.script("POST", CHAT, answer(body))
    sc = start()
    monkeypatch.setattr(ThreadPoolExecutor, "submit", full)
    assert post(sc) == body
    assert results(sc) == {"gated unknown": 1}  # quality-ok: label values #40
    wait_for(lambda: sc.app.proxy.budget.free == 32 * 1024 * 1024)
    held = [item() for item in queued] + [future.result(5) for future in taken]
    assert held == [None]  # no line is parsed once the budget is back


def chunked(body: bytes) -> Any:
    """A 200 of no declared length, as Ollama streams one."""

    async def run(send: Any, fake: Any, receive: Any = None) -> None:
        headers = [(b"content-type", NDJSON)]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body, "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    return run


@pytest.mark.td("MN15")
@pytest.mark.parametrize(
    "moment", ["before-the-write", "during-the-write", "while-a-declared-end-waits"]
)
@pytest.mark.parametrize(
    ("body", "expected"), [(DONE, {}), (ERROR + DONE, {"gated failed": 1})], ids=["good", "failed"]
)
def test_a_client_gone_before_the_end_is_written_is_not_ok(
    fake_ollama: FakeOllama,
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    expected: dict[str, int],
    moment: str,
) -> None:
    send = RequestResponseCycle.send
    close = httpx.AsyncClient.aclose
    cycles: list[RequestResponseCycle] = []
    leaving: list[asyncio.Task[None]] = []
    declared = moment == "while-a-declared-end-waits"
    read = threading.Event()  # the client has every byte before the end

    async def leave() -> None:
        while not read.is_set():
            await asyncio.sleep(0.01)
        sock.close()
        while not cycles[0].disconnected:
            await asyncio.sleep(0.01)

    async def watched(cycle: RequestResponseCycle, message: Any) -> None:
        server = cycle.scope["server"]  # the fake Ollama runs on uvicorn too
        if server is not None and server[1] == sc.port:
            cycles[:] = [cycle]
            end = message["type"] == "http.response.body" and not message.get("more_body")
            if end and moment == "during-the-write":
                await leave()
                await asyncio.sleep(0)  # a write that waits lets the disconnect wake the watcher
            if end and declared:  # the server's buffer is full: its send() waits
                cycle.flow.pause_writing()
                leaving.append(asyncio.ensure_future(leave()))
        await send(cycle, message)  # the server's own: silent once the client is gone

    async def closing(client: httpx.AsyncClient) -> None:
        if moment == "before-the-write" and cycles and not sock._closed:  # type: ignore[attr-defined]
            await leave()
        await close(client)

    fake_ollama.script("POST", CHAT, answer(body) if declared else chunked(body))
    sc = start()
    monkeypatch.setattr(RequestResponseCycle, "send", watched)
    monkeypatch.setattr(httpx.AsyncClient, "aclose", closing)
    with raw_connect(sc.port) as sock:  # `leave` closes it first; this covers a failure
        sock.sendall(
            b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s"
            % (len(BODY), BODY)
        )
        got = b""
        while not got.endswith(body if declared else body + b"\r\n"):
            chunk = sock.recv(4096)
            assert chunk, got  # closed before the end: fail, not spin
            got += chunk
        read.set()
        ended(sc.app, 1)
        assert results(sc) == expected


@pytest.mark.td("MN15")
@pytest.mark.parametrize(("body", "expected"), [(DONE, {}), (ERROR + DONE, {"gated failed": 1})])
def test_an_end_the_client_never_got_is_not_ok(
    fake_ollama: FakeOllama,
    start: Start,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    expected: dict[str, int],
) -> None:
    send = RequestResponseCycle.send

    async def gone(cycle: RequestResponseCycle, message: Any) -> None:
        server = cycle.scope["server"]  # the fake Ollama runs on uvicorn too
        ours = server is not None and server[1] == sc.port
        if ours and message["type"] == "http.response.body" and not message.get("more_body"):
            raise OSError("the client is gone")
        await send(cycle, message)

    fake_ollama.script("POST", CHAT, answer(body))
    sc = start()
    monkeypatch.setattr(RequestResponseCycle, "send", gone)
    with httpx.Client(base_url=sc.url) as client, contextlib.suppress(httpx.HTTPError):
        client.post(CHAT, content=BODY)  # cut short only if the answer is chunked
    ended(sc.app, 1)
    assert results(sc) == expected
