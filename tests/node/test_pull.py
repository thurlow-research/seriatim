"""`seriatim-node pull` and `show-config` (TD-slice-5 §9: PV1-PV6, SC1)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from seriatim_node import app, pull

KEY = "seriatim_test_pull_key"
URL = "http://sidecar.invalid:8000"
OK = b'{"status":"pulling"}\n{"status":"success"}\n'


class Chunks(httpx.AsyncByteStream):
    """A body sent in pieces; `hang` then never ends it, and `gap` waits before each piece."""

    def __init__(self, *chunks: bytes, hang: bool = False, gap: float = 0) -> None:
        self.chunks = chunks
        self.hang = hang
        self.gap = gap

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            await anyio.sleep(self.gap)
            yield chunk
        if self.hang:
            await anyio.Event().wait()


def sidecar(
    stream: bytes | Chunks = OK,
    status: int = 200,
    tags: Any = None,
    tags_status: int = 200,
    seen: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    listing = {"models": [{"name": "llama3:latest"}]} if tags is None else tags

    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path == "/api/pull":
            if isinstance(stream, Chunks):
                return httpx.Response(status, stream=stream)
            return httpx.Response(status, content=stream)
        body = listing if isinstance(listing, bytes) else json.dumps(listing).encode()
        return httpx.Response(tags_status, content=body)

    return httpx.MockTransport(handle)


def pulled(transport: httpx.MockTransport, model: str = "llama3", **kwargs: Any) -> pull.PullResult:
    async def run() -> pull.PullResult:
        return await pull.pull_and_verify(URL, KEY, model, transport=transport, **kwargs)

    return anyio.run(run)


@pytest.mark.td("PV1")
@pytest.mark.parametrize("model", ["llama3", "Llama3:latest", "registry.ollama.ai/library/llama3"])
def test_a_good_stream_and_a_listed_model_succeed(model: str) -> None:
    seen: list[httpx.Request] = []
    assert pulled(sidecar(seen=seen), model) == pull.PullResult(True)
    assert [(r.method, str(r.url)) for r in seen] == [
        ("POST", f"{URL}/api/pull"),
        ("GET", f"{URL}/api/tags"),
    ]
    assert {r.headers["authorization"] for r in seen} == {f"Bearer {KEY}"}
    assert json.loads(seen[0].content) == {"model": model}


@pytest.mark.td("PV1")
def test_the_key_does_not_follow_a_redirect() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(307, headers={"location": "http://other.invalid/api/pull"})

    assert pulled(httpx.MockTransport(handle)) == pull.PullResult(False, "pull", "HTTP 307")
    assert [r.url.host for r in seen] == ["sidecar.invalid"]


@pytest.mark.td("PV2")
@pytest.mark.parametrize(
    ("stream", "status", "step", "reason"),
    [
        (b'{"error":"no such model"}\n', 200, "stream", "reported an error"),
        (b'{"error":""}\n{"status":"success"}\n', 200, "stream", "reported an error"),
        (OK, 500, "pull", "HTTP 500"),
        (b'not json\n{"status":"success"}\n', 200, "stream", "not a JSON object"),
        (b'["a"]\n{"status":"success"}\n', 200, "stream", "not a JSON object"),
        (b'{"total":NaN}\n{"status":"success"}\n', 200, "stream", "not a JSON object"),
        (b'{"total":-Infinity}\n{"status":"success"}\n', 200, "stream", "not a JSON object"),
        (b"\xff\n", 200, "stream", "not a JSON object"),
        (b"x" * (pull.MAX_RECORD_BYTES + 1), 200, "stream", "too long"),
        (b"x" * (pull.MAX_RECORD_BYTES + 1) + b"\n", 200, "stream", "too long"),
    ],
)
def test_an_error_a_bad_status_and_a_bad_record_fail(
    stream: bytes, status: int, step: str, reason: str
) -> None:
    result = pulled(sidecar(stream, status))
    assert (result.ok, result.step) == (False, step)
    assert reason in result.reason


@pytest.mark.td("PV3")
@pytest.mark.parametrize(
    "stream",
    [
        b"",
        b'{"status":"pulling"}\n',
        b'{"status":"success"}\n{"status":"pulling"}\n',
        b'{"status":"success","more":1}\n',
    ],
)
def test_a_stream_that_does_not_end_with_success_fails(stream: bytes) -> None:
    assert pulled(sidecar(stream)) == pull.PullResult(
        False, "stream", "the stream did not end with success"
    )


@pytest.mark.td("PV3")
def test_a_final_success_needs_no_newline_and_may_arrive_in_pieces() -> None:
    stream = Chunks(b'{"status":"pull', b'ing"}\n\n{"status":', b'"success"}')
    assert pulled(sidecar(stream)).ok


@pytest.mark.td("PV3")
def test_a_broken_stream_fails() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError(f"broken {KEY}")

    assert pulled(httpx.MockTransport(handle)) == pull.PullResult(
        False, "pull", "RemoteProtocolError"
    )


@pytest.mark.td("PV4")
def test_a_stall_fails() -> None:
    stream = Chunks(b'{"status":"pulling"}\n', hang=True)
    result = pulled(sidecar(stream), stall_timeout_s=0.05, total_timeout_s=30)
    assert result == pull.PullResult(False, "stream", "stall timeout")


@pytest.mark.td("PV4")
def test_an_overrun_fails_though_records_keep_arriving() -> None:
    stream = Chunks(*[b'{"status":"pulling"}\n'] * 1000, gap=0.02)
    result = pulled(sidecar(stream), stall_timeout_s=30, total_timeout_s=0.2)
    assert result == pull.PullResult(False, "stream", "total timeout")


@pytest.mark.td("PV4")
def test_blank_lines_do_not_put_off_a_stall() -> None:
    stream = Chunks(*[b"\n"] * 100, OK, gap=0.02)
    result = pulled(sidecar(stream), stall_timeout_s=0.2, total_timeout_s=30)
    assert result == pull.PullResult(False, "stream", "stall timeout")


@pytest.mark.td("PV4")
def test_an_overrun_fails_when_nothing_waits() -> None:
    result = pulled(sidecar(), on_progress=lambda _: time.sleep(0.1), total_timeout_s=0.05)
    assert result == pull.PullResult(False, "stream", "total timeout")


@pytest.mark.td("PV4")
def test_a_reader_that_stops_reading_does_not_hold_up_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    class Stuck(io.StringIO):
        def write(self, text: str) -> int:
            release.wait(30)
            return len(text)

    monkeypatch.setattr(pull, "OUTPUT_GRACE_S", 0.05)
    stream = Chunks(b'{"status":"pulling"}\n', hang=True)
    argv = [*ARGS, "--total-timeout", "0.1"]
    start = time.monotonic()
    try:
        code = pull.pull_command(argv, Stuck(), {pull.KEY_VAR: KEY}, sidecar(stream))
    finally:
        release.set()
    assert code == 1
    assert time.monotonic() - start < 10


@pytest.mark.td("PV4")
def test_a_listing_matched_after_the_stall_timeout_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(name: str) -> str:
        time.sleep(0.15)
        return name

    monkeypatch.setattr(pull, "normalise_name", slow)
    result = pulled(sidecar(tags={"models": [{"name": "llama3"}]}), stall_timeout_s=0.2)
    assert result == pull.PullResult(False, "verify", "stall timeout")


@pytest.mark.td("PV4")
def test_a_reader_that_resumes_after_the_total_timeout_gets_no_success() -> None:
    class Late(io.StringIO):
        def write(self, text: str) -> int:
            if text.startswith("pulled"):
                time.sleep(0.6)
            return super().write(text)

    argv = [*ARGS, "--total-timeout", "0.3"]
    assert pull.pull_command(argv, Late(), {pull.KEY_VAR: KEY}, sidecar()) == 1


@pytest.mark.td("PV6")
def test_output_that_cannot_be_written_is_not_a_success() -> None:
    out = io.StringIO()
    out.close()
    assert pull.pull_command(ARGS, out, {pull.KEY_VAR: KEY}, sidecar()) == 1


@pytest.mark.td("PV5")
@pytest.mark.parametrize(
    ("tags", "status", "reason"),
    [
        ({"models": []}, 200, "not listed"),
        ({"models": [{"name": "llama3:8b"}, {"name": 1}, "llama3"]}, 200, "not listed"),
        ({"models": None}, 200, "can't be read"),
        ({}, 200, "can't be read"),
        (b"<html>", 200, "can't be read"),
        (b'{"models":[{"name":"llama3","size":Infinity}]}', 200, "can't be read"),
        ({"models": [{"name": "llama3"}]}, 503, "HTTP 503"),
        (b" " * (pull.MAX_TAGS_BYTES + 1), 200, "too long"),
    ],
)
def test_a_missing_model_or_an_unreadable_listing_fails(
    tags: Any, status: int, reason: str
) -> None:
    result = pulled(sidecar(tags=tags, tags_status=status))
    assert (result.ok, result.step) == (False, "verify")
    assert reason in result.reason


@pytest.mark.td("PV6")
def test_each_record_reaches_the_caller_before_the_next_is_read() -> None:
    log: list[tuple[str, str]] = []

    class Watched(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for status in ("pulling", "success"):
                log.append(("sent", status))
                yield json.dumps({"status": status}).encode() + b"\n"

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/pull":
            return httpx.Response(200, stream=Watched())
        return httpx.Response(200, json={"models": [{"name": "llama3"}]})

    result = pulled(
        httpx.MockTransport(handle), on_progress=lambda r: log.append(("got", r["status"]))
    )
    assert result.ok
    assert log == [(who, what) for what in ("pulling", "success") for who in ("sent", "got")]


@pytest.mark.td("PV6")
@pytest.mark.parametrize(
    ("key", "error"),
    [
        (KEY, "x" * 480 + KEY),  # across the point where the reason is cut
        ('quoted"\\key', 'bad quoted"\\key'),  # JSON escapes it
        (KEY, {"nested": [KEY, {KEY: 1}]}),
    ],
)
def test_no_part_of_the_key_reaches_a_reason_or_a_record(key: str, error: Any) -> None:
    records: list[dict[str, Any]] = []

    async def run() -> pull.PullResult:
        stream = json.dumps({"error": error}).encode()
        return await pull.pull_and_verify(
            URL, key, "llama3", transport=sidecar(stream), on_progress=records.append
        )

    result = anyio.run(run)
    shown = result.reason + json.dumps(records)
    assert not result.ok
    assert key[:6] not in shown and json.dumps(key)[1:7] not in shown


def command(
    argv: list[str], transport: httpx.MockTransport | None = None, key: str = KEY
) -> tuple[int, str]:
    out = io.StringIO()
    code = pull.pull_command(argv, out, {pull.KEY_VAR: key}, transport)
    return code, out.getvalue()


ARGS = ["--url", URL, "--model", "llama3"]


@pytest.mark.td("PV6")
def test_the_command_prints_the_records_and_one_result_line() -> None:
    code, out = command(ARGS, sidecar())
    assert code == 0
    assert [*map(json.loads, out.splitlines()[:-1])] == [
        {"status": "pulling"},
        {"status": "success"},
    ]
    assert out.splitlines()[-1].split() == ["pulled", "llama3"]


@pytest.mark.td("PV6")
def test_a_failure_names_its_step_and_never_prints_the_key() -> None:
    code, out = command(ARGS, sidecar(json.dumps({"error": f"bad {KEY}"}).encode()))
    assert code == 1
    assert out.splitlines()[-1].startswith("failed llama3: stream: ")
    assert KEY not in out


@pytest.mark.td("PV6")
@pytest.mark.parametrize(
    ("argv", "key"),
    [
        ([], KEY),
        ([*ARGS, "--key", KEY], KEY),
        ([*ARGS, "--stall-timeout", "0"], KEY),
        ([*ARGS, "--total-timeout", "nan"], KEY),
        (["--url", "http://user@sidecar.invalid", "--model", "m"], KEY),
        (["--url", "ftp://sidecar.invalid", "--model", "m"], KEY),
        (ARGS, ""),
        (ARGS, f"{KEY}\n"),
    ],
)
def test_bad_usage_exits_2_without_the_key(
    argv: list[str], key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(argv, key=key) == (2, "")
    err = capsys.readouterr().err
    assert "error:" in err
    assert KEY not in err


def environment(tmp_path: Path) -> dict[str, str]:
    config = tmp_path / "node.toml"
    config.write_text(
        'slots = 3\nretry_after_s = 20\n[[keys]]\nid = "a"\nscope = "admin"\n'
        f'sha256 = "{"ab" * 32}"\n'
    )
    return {"SERIATIM_NODE_CONFIG": str(config), "SERIATIM_NODE_SLOTS": "2"}


@pytest.mark.td("SC1")
def test_show_config_prints_the_resolved_settings_and_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    assert app.main(["show-config"]) == 0
    out = capsys.readouterr().out
    shown = json.loads(out)
    assert (shown["slots"], shown["retry_after_s"], shown["listen_port"]) == (2, 20, 11434)
    assert "keys" not in shown and "abab" not in out


@pytest.mark.td("SC1")
def test_show_config_writes_ascii_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name, value in environment(tmp_path).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SERIATIM_NODE_OLLAMA_KV_CACHE_TYPE", "q8_0")
    directory = tmp_path / "\u0141"
    monkeypatch.setenv("SERIATIM_NODE_METRICS_TEXTFILE_DIR", str(directory))
    assert app.main(["show-config"]) == 0
    out = capsys.readouterr().out
    assert out.isascii()
    assert json.loads(out)["metrics_textfile_dir"] == str(directory)


@pytest.mark.td("SC1")
def test_show_config_refuses_an_invalid_configuration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SERIATIM_NODE_SLOTS", "0")
    assert app.main(["show-config"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "SERIATIM_NODE_SLOTS" in captured.err


@pytest.mark.td("SC1")
def test_main_dispatches_pull(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(pull.KEY_VAR, raising=False)
    assert app.main(["pull", *ARGS]) == 2
    assert pull.KEY_VAR in capsys.readouterr().err


@pytest.mark.process
@pytest.mark.td("SC1")
@pytest.mark.parametrize(("argv", "code"), [(["show-config"], 0), (["pull"], 2)])
def test_python_m_dispatches_both(tmp_path: Path, argv: list[str], code: int) -> None:
    # The rest is inherited: Windows can't import asyncio without SYSTEMROOT.
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("SERIATIM_")}
    done = subprocess.run(  # nosec B603 # this interpreter and the package under test
        [sys.executable, "-m", "seriatim_node", *argv],
        env=inherited | environment(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == code, done.stderr


# `pull_command` on the real stdout, with more progress than a pipe holds.
CHILD = """
import sys, httpx
from seriatim_node import pull

pull.OUTPUT_GRACE_S = 0.5
body = b'{"status":"%s"}\\n' % (b"x" * 1000) * 500 + b'{"status":"success"}\\n'


def handle(request):
    if request.url.path == "/api/pull":
        return httpx.Response(200, content=body)
    return httpx.Response(200, json={"models": [{"name": "m"}]})


argv = ["--url", "http://sidecar.invalid", "--model", "m"]
transport = httpx.MockTransport(handle)
sys.exit(pull.pull_command(argv, sys.stdout, {pull.KEY_VAR: "k"}, transport))
"""


@pytest.mark.process
@pytest.mark.td("PV4")
@pytest.mark.parametrize(("reading", "code"), [(True, 0), (False, 1)])
def test_the_process_ends_whether_or_not_its_output_is_read(reading: bool, code: int) -> None:
    with subprocess.Popen(  # nosec B603 # this interpreter and the package under test
        [sys.executable, "-c", CHILD], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as child:
        assert child.stdout is not None
        try:
            out = child.stdout.read() if reading else b""
            assert child.wait(timeout=60) == code
        finally:
            child.kill()
    if reading:
        assert out.splitlines()[-1] == b"pulled m"
