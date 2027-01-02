"""`seriatim-node pull --own-account-peer`: the key is written only to a connection whose other
end is a socket of the puller's account (TD-slice-6 §8). The servers here are real, on loopback."""

from __future__ import annotations

import io
import os
import shutil
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from seriatim_node import pull

KEY = "sk-peer-secret"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="macOS option: needs getuid")


@contextmanager
def sidecar(
    received: list[tuple[str, int]], accepted: Callable[[int, int], None] = lambda *_: None
) -> Iterator[int]:
    """A server that answers a good pull and listing, one connection each, and records the
    method and client port of each request. `accepted` gets the server's and the client's port
    of each connection before it is served."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self._answer(b'{"status":"success"}\n')

        def do_GET(self) -> None:
            self._answer(b'{"models":[{"name":"llama3:latest"}]}')

        def _answer(self, body: bytes) -> None:
            assert self.headers["Authorization"] == f"Bearer {KEY}"
            received.append((self.command, self.client_address[1]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    class Server(ThreadingHTTPServer):
        def get_request(self) -> tuple[socket.socket, Any]:
            connection, address = super().get_request()
            accepted(self.server_address[1], address[1])
            return connection, address

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def run_pull(port: int) -> pull.PullResult:
    async def run() -> pull.PullResult:
        return await pull.pull_and_verify(
            f"http://127.0.0.1:{port}", KEY, "llama3", own_account_peer=True
        )

    return anyio.run(run)


@pytest.mark.parametrize("confirmed", [0, 1])
def test_the_key_is_not_written_to_an_unconfirmed_connection(
    confirmed: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    received: list[tuple[str, int]] = []
    connections: list[int] = []
    listed = tmp_path / "sockets"  # what the stand-in lsof reports
    listed.write_text("")
    script = tmp_path / "lsof"
    script.write_text(f'#!/bin/sh\ncat "{listed}"\n')
    script.chmod(0o700)

    def accepted(port: int, client_port: int) -> None:
        connections.append(client_port)
        if len(connections) <= confirmed:
            listed.write_text(f"n127.0.0.1:{port}->127.0.0.1:{client_port}\n")

    monkeypatch.setattr(pull, "LSOF", str(script))
    monkeypatch.setattr(pull, "PEER_WAIT_S", 1.0)
    with sidecar(received, accepted) as port:
        result = run_pull(port)
    assert result == pull.PullResult(
        False,
        ["pull", "verify"][confirmed],
        "the connection's other end is not confirmed as this account's",
    )
    assert [method for method, _ in received] == ["POST"][:confirmed]


def test_a_missing_lsof_refuses(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    received: list[tuple[str, int]] = []
    monkeypatch.setattr(pull, "LSOF", str(tmp_path / "no-lsof"))
    with sidecar(received) as port:
        assert not run_pull(port).ok
    assert received == []


@pytest.mark.skipif(shutil.which("lsof") is None, reason="no lsof here")
def test_the_real_lsof_confirms_a_server_of_this_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[tuple[str, int]] = []
    monkeypatch.setattr(pull, "LSOF", shutil.which("lsof"))
    with sidecar(received) as port:
        out = io.StringIO()
        argv = ["--url", f"http://127.0.0.1:{port}", "--model", "llama3", "--own-account-peer"]
        assert pull.pull_command(argv, out, {pull.KEY_VAR: KEY}) == 0
    assert [method for method, _ in received] == ["POST", "GET"]


def test_lsof_is_asked_for_this_accounts_sockets_on_the_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = tmp_path / "lsof"
    script.write_text(
        f'#!/bin/sh\necho "$@" >"{tmp_path}/args"\nprintf "p1\\nf3\\nna->b\\n"\nexit 1\n'
    )
    script.chmod(0o700)
    monkeypatch.setattr(pull, "LSOF", str(script))
    assert anyio.run(pull._own_sockets, 1234) == ["a->b"]
    args = (tmp_path / "args").read_text().split()
    assert args == ["-nP", "-a", "-u", str(os.getuid()), "-iTCP:1234", "-Fn"]


@pytest.mark.skipif(shutil.which("lsof") is None, reason="no lsof here")
def test_a_connection_has_no_confirmed_other_end_until_it_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The puller's own end of it, which is listed, names the addresses the other way round."""
    monkeypatch.setattr(pull, "LSOF", shutil.which("lsof"))
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            wanted = f"127.0.0.1:{port}->127.0.0.1:{client.getsockname()[1]}"
            before = anyio.run(pull._own_sockets, port)
            accepted, _ = server.accept()
            with accepted:
                after = anyio.run(pull._own_sockets, port)
    assert wanted not in before
    assert wanted in after


def test_a_callers_transport_is_refused_before_any_request() -> None:
    """The check is a hook of httpx's own transport: another one need never call it."""
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b'{"status":"success"}\n')

    async def run() -> pull.PullResult:
        return await pull.pull_and_verify(
            "http://127.0.0.1:1",
            KEY,
            "llama3",
            transport=httpx.MockTransport(answer),
            own_account_peer=True,
        )

    assert anyio.run(run) == pull.PullResult(
        False, "pull", "the peer check works only with the default transport"
    )
    assert requests == []
