"""The sidecar's request, error, admission, drain and hold counters (SPEC REQ-67;
TD-slice-4d §2.3): MN2 to MN5, through a running sidecar. Each reads the app's registry as the
writer renders it."""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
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
    all_free,
    closed_port,
    raw_connect,
    ready_gate,
    replay,
    reset_after,
    status,
    wait_for,
)

from seriatim_node import metrics, proxy
from seriatim_node.app import ErrorCode

# The repository's, found upwards: the mutation gate runs a copy of tests/ under node/mutants/.
ADR = next(
    p / "docs/adr/ADR-001-architecture.md"
    for p in Path(__file__).resolve().parents
    if (p / "docs/adr/ADR-001-architecture.md").is_file()
)
CHAT = "/api/chat"
BODY = b'{"model":"m","messages":[]}'
Start = Callable[..., Sidecar]


def counts(app: Any, family: str) -> dict[str, float]:
    """The family's series that are not 0, keyed by their label values joined with a space."""
    out = {}
    for row in app.metrics.render([]).decode().splitlines():
        series, _, value = row.rpartition(" ")
        if series.startswith(f"seriatim_node_{family}{{") and float(value):
            out[" ".join(re.findall(r'="([^"]*)"', series))] = float(value)
    return out


def holds(app: Any) -> float:
    rows = app.metrics.render([]).decode().splitlines()
    (row,) = [r for r in rows if r.startswith("seriatim_node_hold_seconds_count")] or ["x 0"]
    return float(row.rsplit(" ", 1)[1])


def ended(app: Any, requests: int) -> None:
    """Wait for every request to end. Its log line is written before it is counted, and a line
    written after the test's body breaks the outcome line the flake guard reads."""
    wait_for(lambda: sum(counts(app, "requests_total").values()) == requests)


@pytest.mark.td("MN5")
def test_the_error_codes_are_the_sidecars_rows_of_the_contract() -> None:
    by_sidecar: set[str] = set()
    for row in ADR.read_text(encoding="utf-8").splitlines():
        cells = [cell.strip() for cell in row.split("|")]
        if len(cells) == 7 and cells[5].split(" ")[0] in ("sidecar", "both"):
            names = re.sub(r"\(.*\)", "", cells[1])
            by_sidecar.update(re.findall(r"`([A-Z_]+)`", names))
    assert set(metrics.SIDECAR_CODES) == by_sidecar
    assert len(metrics.SIDECAR_CODES) == len(by_sidecar)
    assert by_sidecar <= {code.value for code in ErrorCode}


@pytest.mark.td("MN2", "MN4", "MN5")
def test_an_acquired_and_a_busy_request(fake_ollama: FakeOllama, sidecar: Start) -> None:
    hold = Hold()
    fake_ollama.script("POST", CHAT, hold)
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        first = raw_connect(sc.port)
        first.sendall(
            b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s"
            % (len(BODY), BODY)
        )
        hold.wait_entered()
        assert client.post(CHAT, content=BODY).status_code == 429
        hold.release()
        wait_for(lambda: counts(sc.app, "admissions_total").get("acquired"))
        first.close()
    assert counts(sc.app, "admissions_total") == {"acquired": 1, "busy": 1}
    assert counts(sc.app, "errors_total") == {"GPU_BUSY": 1}
    assert counts(sc.app, "requests_total")["gated 4xx"] == 1
    ended(sc.app, 2)
    assert counts(sc.app, "requests_total")["gated 2xx"] == 1
    assert holds(sc.app) == 1


@pytest.mark.td("MN2", "MN5")
def test_the_refusals_and_a_rejection_after_the_slot(
    fake_ollama: FakeOllama, sidecar: Start
) -> None:
    limits = [("m:latest", 4096)]
    sc = sidecar(fake_ollama.url, num_ctx_limits=limits)  # a new gate is starting
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 503
    ended(sc.app, 1)
    assert counts(sc.app, "admissions_total") == {"refused": 1}
    assert counts(sc.app, "errors_total") == {"NODE_STARTING": 1}

    sc = sidecar(fake_ollama.url, gate=ready_gate()[0], num_ctx_limits=limits)
    with httpx.Client(base_url=sc.url) as client:
        over = b'{"model":"m","messages":[],"options":{"num_ctx":8192}}'
        assert client.post(CHAT, content=over).status_code == 422
        wait_for(lambda: all_free(sc.gate))
        # A `num_ctx` refusal is `refused` only, though a slot was taken.
        assert counts(sc.app, "admissions_total") == {"refused": 1}
        assert client.post(CHAT, content=b"not json").status_code == 400
        wait_for(lambda: counts(sc.app, "admissions_total").get("rejected"))
    assert counts(sc.app, "admissions_total") == {"refused": 1, "rejected": 1}
    ended(sc.app, 2)
    assert counts(sc.app, "drains_total") == {}
    assert holds(sc.app) == 2


@pytest.mark.td("MN2", "MN3")
def test_a_failed_connect_is_acquired_and_counts_no_drain(sidecar: Start) -> None:
    sc = sidecar(f"http://127.0.0.1:{closed_port()}", gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 502
    ended(sc.app, 1)
    assert counts(sc.app, "admissions_total") == {"acquired": 1}
    assert counts(sc.app, "drains_total") == {}
    assert counts(sc.app, "errors_total") == {"UPSTREAM_UNAVAILABLE": 1}


@pytest.mark.td("MN3")
def test_a_clean_end_counts_no_drain(fake_ollama: FakeOllama, sidecar: Start) -> None:
    fake_ollama.script("POST", CHAT, replay("chat.nostream"))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        client.post(CHAT, content=BODY)
    ended(sc.app, 1)
    assert counts(sc.app, "drains_total") == {}


@pytest.mark.td("MN3", "MN5")
def test_a_broken_stream_drains_as_upstream_error(fake_ollama: FakeOllama, sidecar: Start) -> None:
    fake_ollama.script("POST", CHAT, abort_body(b'{"done":false}\n', 100))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        with pytest.raises(httpx.HTTPError):
            client.post(CHAT, content=BODY)
    ended(sc.app, 1)
    assert counts(sc.app, "drains_total") == {"upstream_error": 1}


@pytest.mark.td("MN3")
def test_a_client_that_leaves_drains_as_disconnect(fake_ollama: FakeOllama, sidecar: Start) -> None:
    hold = Hold()
    fake_ollama.script("POST", CHAT, hold)
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    sock = raw_connect(sc.port)
    sock.sendall(
        b"POST /api/chat HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s" % (len(BODY), BODY)
    )
    hold.wait_entered()
    sock.close()
    wait_for(lambda: counts(sc.app, "drains_total"))
    assert counts(sc.app, "drains_total") == {"disconnect": 1}
    ended(sc.app, 1)
    assert counts(sc.app, "requests_total") == {"gated none": 1}
    hold.release_all()


@pytest.mark.td("MN3", "MN5")
def test_the_hold_limit_drains_as_deadline(fake_ollama: FakeOllama, sidecar: Start) -> None:
    hold = Hold()
    fake_ollama.script("POST", CHAT, hold)
    sc = sidecar(fake_ollama.url, gate=ready_gate(max_hold_s=0.3)[0])
    started = time.monotonic()
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 504
    assert time.monotonic() - started >= 0.3
    ended(sc.app, 1)
    assert counts(sc.app, "drains_total") == {"deadline": 1}
    assert counts(sc.app, "errors_total") == {"LOCK_HOLD_EXCEEDED": 1}
    hold.release_all()


@pytest.mark.td("MN5")
def test_an_in_stream_record_counts_and_ollamas_own_error_does_not(
    fake_ollama: FakeOllama, sidecar: Start
) -> None:
    fake_ollama.script("GET", "/api/tags", status(500, b'{"error":"x"}'))
    ndjson = [(b"content-type", b"application/x-ndjson")]
    fake_ollama.script("POST", CHAT, reset_after(ndjson, b'{"done":false}\n'))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        assert client.get("/api/tags").status_code == 500
        assert counts(sc.app, "errors_total") == {}
        with pytest.raises(httpx.HTTPError):
            client.post(CHAT, content=BODY)
    ended(sc.app, 2)
    assert counts(sc.app, "errors_total") == {"UPSTREAM_STREAM_BROKEN": 1}


@pytest.mark.td("MN3")
def test_an_end_with_no_other_cause_drains_as_cancel(
    fake_ollama: FakeOllama, sidecar: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> bool:
        raise RuntimeError("not a transport error")

    monkeypatch.setattr(proxy, "upstream_framed", broken)
    fake_ollama.script("POST", CHAT, replay("chat.nostream"))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        with contextlib.suppress(httpx.HTTPError):
            client.post(CHAT, content=BODY)
    ended(sc.app, 1)
    assert counts(sc.app, "drains_total") == {"cancel": 1}


@pytest.mark.td("MN4")
def test_a_response_start_that_fails_to_write_is_none(
    fake_ollama: FakeOllama, sidecar: Start
) -> None:
    def refuse_the_start(app: Any) -> Any:
        async def asgi(scope: Any, receive: Any, send: Any) -> None:
            async def failing(message: Any) -> None:
                if message["type"] == "http.response.start":
                    raise OSError("the client is gone")
                await send(message)

            await app(scope, receive, failing if scope["type"] == "http" else send)

        return asgi

    sc = sidecar(fake_ollama.url, wrap=refuse_the_start)
    with httpx.Client(base_url=sc.url) as client:
        with contextlib.suppress(httpx.HTTPError):
            client.get("/seriatim/nothing")
    wait_for(lambda: counts(sc.app, "requests_total"))
    assert counts(sc.app, "requests_total") == {"seriatim none": 1}  # quality-ok: label values #40


@pytest.mark.td("MN4")
def test_starlettes_500_is_5xx_and_a_missing_raw_path_is_unclassified(
    fake_ollama: FakeOllama, sidecar: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> None:
        raise RuntimeError("the handler broke")

    def no_raw_path(app: Any) -> Any:
        async def asgi(scope: Any, receive: Any, send: Any) -> None:
            if scope.get("path") == "/gone":
                del scope["raw_path"]
            await app(scope, receive, send)

        return asgi

    gate = ready_gate()[0]
    monkeypatch.setattr(gate, "overdue", broken)  # the health handler asks the gate
    sc = sidecar(fake_ollama.url, gate=gate, wrap=no_raw_path)
    # A connection each: the server drops the one whose handler raised.
    assert httpx.get(f"{sc.url}/seriatim/health").status_code == 500
    assert httpx.get(f"{sc.url}/gone").status_code == 500
    wait_for(lambda: sum(counts(sc.app, "requests_total").values()) == 2)
    assert counts(sc.app, "requests_total") == {  # quality-ok: label values, not wording #40
        "seriatim 5xx": 1,
        "unclassified 5xx": 1,
    }


@pytest.mark.td("MN4")
def test_a_status_past_599_counts_as_5xx(fake_ollama: FakeOllama, sidecar: Start) -> None:
    async def send_600(scope: Any, receive: Any, send: Any, *route: Any) -> None:
        await send({"type": "http.response.start", "status": 600, "headers": []})

    sc = sidecar(fake_ollama.url)
    sent: list[Any] = []

    async def main() -> None:
        sc.app.proxy = send_600

        async def send(message: Any) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "raw_path": b"/api/tags",
            "path": "/api/tags",
            "headers": [],
        }
        await sc.app(scope, None, send)

    anyio.run(main)
    assert counts(sc.app, "requests_total") == {"ungated 5xx": 1}


@pytest.mark.td("MN4")
def test_kind_and_status_of_every_request(fake_ollama: FakeOllama, sidecar: Start) -> None:
    fake_ollama.script("GET", "/api/tags", status(200, b"{}"))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        client.get("/seriatim/health")
        client.get("/seriatim/status")
        client.get("/seriatim/nothing")
        client.get("/api/tags")
        client.get("/api//tags")  # refused before `classify`
    wait_for(lambda: sum(counts(sc.app, "requests_total").values()) == 5)
    got = counts(sc.app, "requests_total")
    assert got["ungated 2xx"] == 1
    assert got["unclassified 4xx"] == 1
    assert got["seriatim 4xx"] == 1
    assert sum(v for k, v in got.items() if k.startswith("seriatim ")) == 3
    # The Ollama-made answer has no Seriatim code.
    assert counts(sc.app, "errors_total") == {"NOT_FOUND": 1, "BAD_PATH": 1}
    assert counts(sc.app, "admissions_total") == {}
