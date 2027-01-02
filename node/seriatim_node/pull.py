"""Pull a model through a sidecar and verify it (SPEC REQ-54a; TD-slice-5 §7).

The one implementation of REQ-54's stream rule, for `update-models` (`seriatim-node pull`) and
for the gateway's model rollout (REQ-71). It never reports success for a timeout, a broken
stream or an answer it can't read (G5), and no failure reason carries the key.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import queue
import subprocess  # nosec B404 # only for lsof, with a fixed path and no shell
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TextIO
from urllib.parse import urlsplit

import anyio
import httpx

from seriatim_node.num_ctx import normalise_name

KEY_VAR = "SERIATIM_PULL_KEY"
TOTAL_TIMEOUT_S = 3600.0
STALL_TIMEOUT_S = 300.0
MAX_RECORD_BYTES = 64 * 1024
MAX_TAGS_BYTES = 16 * 1024 * 1024
SUCCESS = {"status": "success"}
PROGRESS_BACKLOG = 1000
OUTPUT_GRACE_S = 10.0
LSOF = "/usr/sbin/lsof"  # macOS's; only `--own-account-peer` runs it
PEER_WAIT_S = 5.0  # for the server to accept the connection, which is when it gets an owner

Progress = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class PullResult:
    """`step` is where it failed: `pull` (the request), `stream` or `verify`; empty on success."""

    ok: bool
    step: str = ""
    reason: str = ""


class _Failed(Exception):
    pass


async def _own_sockets(port: int) -> list[str]:
    """`<local>-><remote>` of each TCP socket on `port` that this process's account holds."""
    done = await anyio.run_process(
        [LSOF, "-nP", "-a", "-u", str(os.getuid()), f"-iTCP:{port}", "-Fn"],
        check=False,  # it exits 1 when it finds nothing
        stderr=subprocess.DEVNULL,
    )
    return [
        line[1:] for line in done.stdout.decode(errors="replace").splitlines() if line[:1] == "n"
    ]


async def _require_own_peer(event: str, info: Mapping[str, Any]) -> None:
    """An httpcore trace hook: it runs on each new connection, before any byte is written to it,
    and refuses one whose other end is not a socket of this process's account (IPv4 only)."""
    if event != "connection.connect_tcp.complete":
        return
    stream = info["return_value"]
    client, server = stream.get_extra_info("client_addr"), stream.get_extra_info("server_addr")
    wanted = f"{server[0]}:{server[1]}->{client[0]}:{client[1]}"
    try:
        with anyio.move_on_after(PEER_WAIT_S):
            while wanted not in await _own_sockets(server[1]):
                await anyio.sleep(0.05)
            return
    except OSError:
        pass
    await stream.aclose()
    raise _Failed("the connection's other end is not confirmed as this account's")


async def pull_and_verify(
    url: str,
    key: str,
    model: str,
    *,
    on_progress: Progress | None = None,
    total_timeout_s: float = TOTAL_TIMEOUT_S,
    stall_timeout_s: float = STALL_TIMEOUT_S,
    transport: httpx.AsyncBaseTransport | None = None,
    own_account_peer: bool = False,
) -> PullResult:
    """REQ-54a's five steps for one sidecar, its admin key and one model.

    `on_progress` runs on the event loop, so it must not block: no timeout can fire while it does.
    With `own_account_peer`, the key is written only to a connection that `_require_own_peer`
    accepts. The check is a hook of httpx's own transport, so it takes no `transport` of the
    caller's, which need never call it.
    """
    if own_account_peer and transport is not None:
        return PullResult(False, "pull", "the peer check works only with the default transport")
    step = "pull"
    extensions = {"trace": _require_own_peer} if own_account_peer else {}
    deadline = time.monotonic() + total_timeout_s
    try:
        with anyio.move_on_after(total_timeout_s):
            # No proxies from the environment and no redirects: the key goes to `url` only.
            async with httpx.AsyncClient(
                base_url=url,
                headers={"Authorization": f"Bearer {key}"},
                timeout=None,  # nosec B113 # every wait is bounded by anyio, total and stall
                trust_env=False,
                transport=transport,
            ) as client:
                request = client.build_request(
                    "POST", "/api/pull", json={"model": model}, extensions=extensions
                )
                with anyio.fail_after(stall_timeout_s):
                    response = await client.send(request, stream=True)
                try:
                    if response.status_code != 200:
                        raise _Failed(f"HTTP {response.status_code}")
                    step = "stream"
                    await _read_stream(response, key, on_progress, stall_timeout_s)
                finally:
                    await response.aclose()
                step = "verify"
                await _verify(client, model, stall_timeout_s, extensions)
                # A timeout only interrupts a wait: buffered answers and a slow caller have none.
                if time.monotonic() < deadline:
                    return PullResult(True)
        return PullResult(False, step, "total timeout")
    except _Failed as e:
        return PullResult(False, step, str(e))
    except TimeoutError:
        return PullResult(False, step, "stall timeout")
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError) as e:
        # The type only: h11's message for a bad header value quotes it, key and all.
        return PullResult(False, step, type(e).__name__)


async def _lines(response: httpx.Response, stall_s: float) -> AsyncIterator[bytes]:
    """The stream's non-blank lines. The stall clock restarts at each one; blank lines, which
    are no record, don't extend it."""
    chunks = response.aiter_bytes()
    pending = b""
    deadline = time.monotonic() + stall_s
    while True:
        if time.monotonic() >= deadline:  # buffered blank lines never wait
            raise TimeoutError
        with anyio.fail_after(deadline - time.monotonic()):
            while b"\n" not in pending:
                if len(pending) > MAX_RECORD_BYTES:
                    raise _Failed("a progress record is too long")
                chunk = await anext(chunks, None)
                if chunk is None:
                    break
                pending += chunk
        line, newline, pending = pending.partition(b"\n")
        if len(line) > MAX_RECORD_BYTES:
            raise _Failed("a progress record is too long")
        if line.strip():
            yield line
            deadline = time.monotonic() + stall_s
        if not newline:
            return


def _redact(value: Any, key: str) -> Any:
    """`value` with the key replaced in every string. Done on the decoded strings, before any
    escaping or cutting could hide the key, or part of it, from the match."""
    if not key:
        return value
    if isinstance(value, str):
        return value.replace(key, "***")
    if isinstance(value, list):
        return [_redact(item, key) for item in value]
    if isinstance(value, dict):
        return {_redact(name, key): _redact(item, key) for name, item in value.items()}
    return value


async def _read_stream(
    response: httpx.Response, key: str, on_progress: Progress | None, stall_s: float
) -> None:
    last: dict[str, Any] | None = None
    async for line in _lines(response, stall_s):
        last = _object(line, "a progress record is not a JSON object")
        if on_progress is not None:
            on_progress(_redact(last, key))
            await anyio.lowlevel.checkpoint()  # lets a timeout fire between buffered records
        if "error" in last:
            error = json.dumps(_redact(last["error"], key))[:500]
            raise _Failed(f"the stream reported an error: {error}")
    if last != SUCCESS:
        raise _Failed("the stream did not end with success")


def _not_json(constant: str) -> Any:
    """`NaN` and `Infinity`: Python reads them, JSON doesn't have them."""
    raise ValueError(constant)


def _object(raw: bytes, failure: str) -> dict[str, Any]:
    try:
        value = json.loads(raw, parse_constant=_not_json)
    except (ValueError, RecursionError):
        raise _Failed(failure) from None
    if not isinstance(value, dict):
        raise _Failed(failure)
    return value


async def _verify(
    client: httpx.AsyncClient, model: str, stall_s: float, extensions: dict[str, Any]
) -> None:
    body = bytearray()
    deadline = time.monotonic() + stall_s  # for the whole step: decoding and matching too
    with anyio.fail_after(stall_s):
        async with client.stream("GET", "/api/tags", extensions=extensions) as response:
            if response.status_code != 200:
                raise _Failed(f"the model listing answered HTTP {response.status_code}")
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_TAGS_BYTES:
                    raise _Failed("the model listing is too long")
    listed = _object(bytes(body), "the model listing can't be read").get("models")
    if not isinstance(listed, list):
        raise _Failed("the model listing can't be read")
    wanted = normalise_name(model)
    for entry in listed:
        if isinstance(entry, dict):
            name = entry.get("name")
            if isinstance(name, str) and normalise_name(name) == wanted:
                if time.monotonic() >= deadline:  # buffered answers never wait
                    raise TimeoutError
                return
    raise _Failed("the model is not listed")


class _Output:
    """Writes lines from a thread of its own, so a reader that stops reading can't hold up the
    event loop and its timeouts. Progress is dropped when the reader is far behind.

    A real file or pipe is written through its descriptor: a thread left stuck inside the
    stream object would hold its lock, and the interpreter needs that lock to exit."""

    def __init__(self, out: TextIO) -> None:
        self._out = out
        self._lines: queue.Queue[str | None] = queue.Queue(PROGRESS_BACKLOG)
        self._failed = False
        try:
            out.flush()
            self._fd: int | None = out.fileno()
        except (OSError, ValueError):  # in memory, or closed
            self._fd = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def progress(self, line: str) -> None:
        try:
            self._lines.put_nowait(line)
        except queue.Full:
            pass

    def finish(self, line: str, deadline: float = math.inf) -> bool:
        """Writes the last line. False if the output didn't all get there before `deadline`."""
        end = min(time.monotonic() + OUTPUT_GRACE_S, deadline)
        try:
            self._lines.put(line, timeout=max(0.0, end - time.monotonic()))
            self._lines.put(None, timeout=max(0.0, end - time.monotonic()))
        except queue.Full:
            return False
        self._thread.join(max(0.0, end - time.monotonic()))
        return not (self._thread.is_alive() or self._failed) and time.monotonic() < deadline

    def _run(self) -> None:
        while (line := self._lines.get()) is not None:
            if not self._failed:
                try:
                    self._write(line + "\n")
                except (OSError, ValueError):  # closed, or an encoding that can't hold it
                    self._failed = True

    def _write(self, text: str) -> None:
        if self._fd is None:
            self._out.write(text)
            self._out.flush()
            return
        data = text.encode(self._out.encoding or "utf-8", "backslashreplace")
        while data:
            data = data[os.write(self._fd, data) :]


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise _Failed(message)


def _seconds(text: str) -> float:
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return value


def pull_command(
    argv: Sequence[str],
    out: TextIO,
    environ: Mapping[str, str] = os.environ,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """`seriatim-node pull --url <sidecar> --model <name>`: progress records as they arrive,
    then one result line. Exit 0 on success, 1 on a failed pull, 2 for bad usage."""
    parser = _Parser(prog="seriatim-node pull", add_help=False, allow_abbrev=False)
    parser.add_argument("--url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--total-timeout", type=_seconds, default=TOTAL_TIMEOUT_S)
    parser.add_argument("--stall-timeout", type=_seconds, default=STALL_TIMEOUT_S)
    parser.add_argument("--own-account-peer", action="store_true")
    key = environ.get(KEY_VAR, "")
    try:
        args = parser.parse_args(list(argv))
        parts = urlsplit(args.url)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            raise _Failed("--url must be an http or https URL with no user info")
        if not (key.isascii() and key.isprintable() and key.strip() == key and key):
            raise _Failed(f"set the node's admin key in {KEY_VAR}")
    except (_Failed, ValueError) as e:
        # Not echoed with the key in it, should someone pass it as an argument.
        message = str(e).replace(key, "***") if key else str(e)
        print(parser.format_usage() + f"seriatim-node pull: error: {message}", file=sys.stderr)
        return 2

    output = _Output(out)

    def show(record: dict[str, Any]) -> None:
        output.progress(json.dumps(record))  # already redacted

    async def run() -> PullResult:
        return await pull_and_verify(
            args.url,
            key,
            args.model,
            on_progress=show,
            total_timeout_s=args.total_timeout,
            stall_timeout_s=args.stall_timeout,
            transport=transport,
            own_account_peer=args.own_account_peer,
        )

    deadline = time.monotonic() + args.total_timeout
    result = anyio.run(run)
    line = (
        f"pulled {args.model}"
        if result.ok
        else f"failed {args.model}: {result.step}: {result.reason}"
    )
    # A success counts only if delivered within the total timeout; a failure gets the full grace.
    written = output.finish(line.replace(key, "***"), deadline if result.ok else math.inf)
    return 0 if result.ok and written else 1
