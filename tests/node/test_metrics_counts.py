"""The sidecar's request, error, admission, drain and hold counters (SPEC REQ-67;
TD-slice-4d §2.3): MN2 to MN5, through a running sidecar. Each reads the app's registry as the
writer renders it."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from harness import (
    Hold,
    abort_body,
    all_free,
    closed_port,
    raw_connect,
    ready_gate,
    replay,
    status,
    wait_for,
)

from seriatim_node import metrics
from seriatim_node.app import ErrorCode

ADR = Path(__file__).parents[2] / "docs/adr/ADR-001-architecture.md"
CHAT = "/api/chat"
BODY = b'{"model":"m","messages":[]}'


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
def test_an_acquired_and_a_busy_request(fake_ollama, sidecar) -> None:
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
    wait_for(lambda: counts(sc.app, "requests_total").get("gated 2xx"))
    assert holds(sc.app) == 1


@pytest.mark.td("MN2", "MN5")
def test_the_refusals_and_a_rejection_after_the_slot(fake_ollama, sidecar) -> None:
    limits = [("m:latest", 4096)]
    sc = sidecar(fake_ollama.url, num_ctx_limits=limits)  # a new gate is starting
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 503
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
    assert counts(sc.app, "drains_total") == {}
    assert holds(sc.app) == 2


@pytest.mark.td("MN2", "MN3")
def test_a_failed_connect_is_acquired_and_counts_no_drain(sidecar) -> None:
    sc = sidecar(f"http://127.0.0.1:{closed_port()}", gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 502
    wait_for(lambda: counts(sc.app, "admissions_total"))
    assert counts(sc.app, "admissions_total") == {"acquired": 1}
    assert counts(sc.app, "drains_total") == {}
    assert counts(sc.app, "errors_total") == {"UPSTREAM_UNAVAILABLE": 1}


@pytest.mark.td("MN3")
def test_a_clean_end_counts_no_drain(fake_ollama, sidecar) -> None:
    fake_ollama.script("POST", CHAT, replay("chat.nostream"))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        client.post(CHAT, content=BODY)
    wait_for(lambda: counts(sc.app, "admissions_total"))
    assert counts(sc.app, "drains_total") == {}


@pytest.mark.td("MN3", "MN5")
def test_a_broken_stream_drains_as_upstream_error(fake_ollama, sidecar) -> None:
    fake_ollama.script("POST", CHAT, abort_body(b'{"done":false}\n', 100))
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    with httpx.Client(base_url=sc.url) as client:
        with pytest.raises(httpx.HTTPError):
            client.post(CHAT, content=BODY)
    wait_for(lambda: counts(sc.app, "drains_total"))
    assert counts(sc.app, "drains_total") == {"upstream_error": 1}


@pytest.mark.td("MN3")
def test_a_client_that_leaves_drains_as_disconnect(fake_ollama, sidecar) -> None:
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
    wait_for(lambda: counts(sc.app, "requests_total"))
    assert counts(sc.app, "requests_total") == {"gated none": 1}
    hold.release_all()


@pytest.mark.td("MN3", "MN5")
def test_the_hold_limit_drains_as_deadline(fake_ollama, sidecar) -> None:
    hold = Hold()
    fake_ollama.script("POST", CHAT, hold)
    sc = sidecar(fake_ollama.url, gate=ready_gate(max_hold_s=0.3)[0])
    started = time.monotonic()
    with httpx.Client(base_url=sc.url) as client:
        assert client.post(CHAT, content=BODY).status_code == 504
    assert time.monotonic() - started >= 0.3
    wait_for(lambda: counts(sc.app, "drains_total"))
    assert counts(sc.app, "drains_total") == {"deadline": 1}
    assert counts(sc.app, "errors_total") == {"LOCK_HOLD_EXCEEDED": 1}
    hold.release_all()


@pytest.mark.td("MN4")
def test_kind_and_status_of_every_request(fake_ollama, sidecar) -> None:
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
