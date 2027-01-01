"""TD-slice-6 §9, NP1: the sidecar's own source check (REQ-15a).

A test can only connect from loopback, so other peers are put in the ASGI scope: the app is
called directly, or served by uvicorn behind a wrapper that renames the socket peer.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from ipaddress import IPv6Address
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from harness import ThreadServer, key_tables, log_lines, make_settings, reserve_socket
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from seriatim_node import app
from seriatim_node.app import create_app
from seriatim_node.auth import new_key
from seriatim_node.config import ConfigError, Settings, load_settings

VAR = "SERIATIM_NODE_ALLOWED_PEERS"
# IPv6's documentation prefix, built from integers: ip-literals refuses it written.
V6_LISTED = str(IPv6Address((0x20010DB8 << 96) + 1))
V6_OTHER = str(IPv6Address((0x20010DB8 << 96) + 2))
LISTED = ("192.0.2.1", "::ffff:192.0.2.2", V6_LISTED)
URL = "http://127.0.0.1:9"  # never contacted: every request here ends in the sidecar


def settings(peers: Sequence[str] | None = LISTED) -> Settings:
    extra: dict[str, Any] = {} if peers is None else {"allowed_peers": ",".join(peers)}
    return make_settings(URL, keys=[("k", "infer", new_key())], **extra)


async def ask(
    sidecar: ASGIApp,
    peer: str | None,
    headers: Sequence[tuple[bytes, bytes]] = (),
    path: bytes = b"/api/chat",
) -> tuple[list[Message], int]:
    """The messages the app sent for one request from `peer`, and how often it read the body."""
    sent: list[Message] = []
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "raw_path": path,
        "path": path.decode(),
        "query_string": b"",
        "headers": [(b"content-length", b"2"), *headers],
        "client": None if peer is None else (peer, 40000),
    }
    await sidecar(scope, receive, send)
    return sent, reads


def code_of(sent: list[Message]) -> str:
    return str(json.loads(sent[1]["body"])["error_code"])


@pytest.mark.td("NP1")
@pytest.mark.parametrize(
    "peer",
    ["192.0.2.9", "::ffff:192.0.2.9", V6_OTHER, None, "not an address"],
    ids=["ipv4", "mapped", "ipv6", "no-peer", "unreadable"],
)
@pytest.mark.parametrize(
    "headers",
    [(), ((b"x-forwarded-for", b"192.0.2.1"), (b"forwarded", b"for=127.0.0.1"))],
    ids=["plain", "forwarded"],
)
@pytest.mark.anyio
async def test_an_unlisted_peer_is_refused_before_auth_and_body(
    peer: str | None, headers: tuple[tuple[bytes, bytes], ...], capsys: pytest.CaptureFixture[str]
) -> None:
    sent, reads = await ask(create_app(settings()), peer, headers)
    assert sent[0]["status"] == 403 and code_of(sent) == "PEER_NOT_ALLOWED"  # not a 401
    assert reads == 0
    assert (b"connection", b"close") in sent[0]["headers"]
    body = json.loads(sent[1]["body"])
    assert body["retryable"] is False and body["replay_safe"] is True
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines()]
    assert [line["event"] for line in lines] == ["peer_refused", "request"]
    assert lines[0]["level"] == "WARNING"
    if peer is not None:
        assert peer not in out and "192.0.2." not in out  # no address, the headers' neither


@pytest.mark.td("NP1")
@pytest.mark.parametrize(
    "peer",
    [
        "127.0.0.1",
        "127.0.0.2",
        "::1",
        "::ffff:127.0.0.1",
        "192.0.2.1",
        "::ffff:192.0.2.1",
        "192.0.2.2",
        "::ffff:192.0.2.2",
        V6_LISTED,
    ],
)
@pytest.mark.anyio
async def test_loopback_and_listed_peers_reach_authentication(
    peer: str, capsys: pytest.CaptureFixture[str]
) -> None:
    sent, _ = await ask(create_app(settings()), peer)
    assert sent[0]["status"] == 401 and code_of(sent) == "AUTH_MISSING"
    assert "peer_refused" not in capsys.readouterr().out


@pytest.mark.td("NP1")
@pytest.mark.anyio
async def test_unset_changes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    sent, _ = await ask(create_app(settings(None)), "192.0.2.9")
    assert code_of(sent) == "AUTH_MISSING"
    assert [line["event"] for line in log_lines(capsys.readouterr().out)] == ["request"]


@pytest.mark.td("NP1")
@pytest.mark.parametrize(("peer", "expected"), [("192.0.2.1", 401), ("192.0.2.9", 403)])
def test_the_peer_is_judged_over_a_real_socket(peer: str, expected: int) -> None:
    sidecar = create_app(settings())

    async def renamed(scope: Scope, receive: Receive, send: Send) -> None:
        await sidecar({**scope, "client": (peer, 40000)}, receive, send)

    server = ThreadServer(renamed, reserve_socket(), lifespan="off").start()
    try:
        response = httpx.post(f"http://127.0.0.1:{server.port}/api/chat", content=b"{}")
    finally:
        server.stop()
    assert response.status_code == expected


@pytest.mark.td("NP1")
def test_the_setting_from_the_file_and_the_environment(tmp_path: Path) -> None:
    path = tmp_path / "node.toml"
    path.write_text(
        'allowed_peers = ["192.0.2.1", "::ffff:192.0.2.2"]\n'
        + key_tables([("k", "infer", new_key())]),
        encoding="utf-8",
    )
    env = {"SERIATIM_NODE_CONFIG": str(path)}
    assert load_settings(env).allowed_peers == ("192.0.2.1", "192.0.2.2")
    assert load_settings(env | {VAR: " 192.0.2.3 ,::1"}).allowed_peers == ("192.0.2.3", "::1")


@pytest.mark.td("NP1")
@pytest.mark.parametrize(
    "value",
    [
        "",
        "192.0.2.1,",
        "gateway.invalid",
        "192.0.2.0/24",
        "192.0.2.1 192.0.2.2",
        "::1%1",
        "192.0.2.1:80",
    ],
)
def test_a_bad_entry_exits_2(
    value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(VAR, value)
    monkeypatch.setenv("SERIATIM_NODE_ALLOW_UNAUTHENTICATED", "true")
    assert app.main([]) == 2
    err = capsys.readouterr().err
    assert VAR in err
    assert not value or value not in err  # a position, never the text


@pytest.mark.td("NP1")
@pytest.mark.parametrize("host", [1, (1 << 64) - 1], ids=["low", "high"])
def test_a_link_local_ipv6_entry_exits_2(
    host: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The socket's address loses its interface, so one entry would admit a peer on any.
    value = str(IPv6Address((0xFE80 << 112) + host))
    monkeypatch.setenv(VAR, f"192.0.2.1,{value}")
    monkeypatch.setenv("SERIATIM_NODE_ALLOW_UNAUTHENTICATED", "true")
    assert app.main([]) == 2
    err = capsys.readouterr().err
    assert VAR in err and "entry 2 is an IPv6 link-local address" in err
    assert value not in err


@pytest.mark.td("NP1")
@pytest.mark.parametrize("toml", ["[]", "[1]", "1"], ids=["empty", "number", "not-a-list"])
def test_a_bad_list_in_the_file_is_refused(toml: str, tmp_path: Path) -> None:
    path = tmp_path / "node.toml"
    path.write_text(f"allowed_peers = {toml}\n", encoding="utf-8")
    with pytest.raises(ConfigError) as refusal:
        load_settings(
            {
                "SERIATIM_NODE_CONFIG": str(path),
                "SERIATIM_NODE_ALLOW_UNAUTHENTICATED": "true",
            }
        )
    assert str(refusal.value).startswith(VAR)


@pytest.mark.td("NP1")
def test_uvicorn_reads_no_proxy_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(app, "load_settings", lambda: settings())
    monkeypatch.setattr(app, "acquire_singleton", lambda _: None)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append(kw))
    assert app.main([]) == 0
    assert calls[0]["proxy_headers"] is False
