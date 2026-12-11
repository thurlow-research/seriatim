"""Tests for the promotion builder's HTTP client, deploy/promote-ppe.py (SPEC REQ-70; #249).

Offline: a fake HTTPS handler stands in for the network, placed ahead of urllib's own in the
builder's real opener, so the redirect policy under test is the one the builder ships.
"""

from __future__ import annotations

import email.message
import importlib.util
import io
import re
import sys
import textwrap
import urllib.error
import urllib.request
import urllib.response
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("promote_ppe", ROOT / "deploy/promote-ppe.py")
pp = importlib.util.module_from_spec(_spec)
sys.modules["promote_ppe"] = pp
_spec.loader.exec_module(pp)

TOKEN = "placeholder-token-249"  # not a credential


def _response(url: str, code: int, body: bytes = b"", location: str | None = None):
    headers = email.message.Message()
    if location is not None:
        headers["Location"] = location
    r = urllib.response.addinfourl(io.BytesIO(body), headers, url, code)
    r.msg = "fake"
    return r


class FakeHTTPS(urllib.request.BaseHandler):
    """Answers https requests from a table of url -> (code, body, location); records each
    request's URL and Authorization header."""

    handler_order = 100  # ahead of urllib's HTTPSHandler (500)

    def __init__(self, table: dict):
        self.table = table
        self.seen: list[tuple[str, str | None]] = []

    def https_open(self, req):
        self.seen.append((req.full_url, req.get_header("Authorization")))
        code, body, location = self.table[req.full_url]
        return _response(req.full_url, code, body, location)

    http_open = https_open


@pytest.fixture
def fake(monkeypatch):
    def install(table: dict) -> FakeHTTPS:
        opener = pp._build_opener()
        handler = FakeHTTPS(table)
        opener.add_handler(handler)
        monkeypatch.setattr(pp, "_OPENER", opener)
        return handler

    return install


def test_call_returns_the_json_body(fake):
    url = f"{pp.API}/repos/o/r/branches/ppe"
    h = fake({url: (200, b'{"commit": {"sha": "abc"}}', None)})
    assert pp.call(TOKEN, "GET", "/repos/o/r/branches/ppe") == {"commit": {"sha": "abc"}}
    assert h.seen == [(url, f"Bearer {TOKEN}")]


@pytest.mark.parametrize("body", [b"", b" \r\n"], ids=["empty", "blank"])
def test_an_empty_body_is_a_named_failure(fake, body):
    fake({f"{pp.API}/x": (200, body, None)})
    with pytest.raises(pp.Fail, match=r"^GET /x: the response is empty$"):
        pp.call(TOKEN, "GET", "/x")


def test_main_exits_1_when_the_first_lookup_returns_an_empty_body(fake, monkeypatch, capsys):
    """Overseer F1 on #273: an empty 200 from the source-branch lookup reached main as None
    and escaped as a TypeError."""
    fake({f"{pp.API}/repos/o/r/branches/feat": (200, b"", None)})
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    err = capsys.readouterr().err
    assert err == "error: GET /repos/o/r/branches/feat: the response is empty\n"
    assert TOKEN not in err


@pytest.mark.parametrize("body", [b"null", b"{}", b"[]"], ids=["null", "object", "list"])
def test_main_exits_1_when_the_first_lookup_has_the_wrong_shape(fake, monkeypatch, capsys, body):
    """Self-review on #273's fix round: valid JSON of the wrong shape escaped main."""
    fake({f"{pp.API}/repos/o/r/branches/feat": (200, body, None)})
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    err = capsys.readouterr().err
    assert err == "error: an API response did not have the expected shape\n"


@pytest.mark.parametrize(
    "target",
    ["https://elsewhere.example/steal", "http://elsewhere.example/steal", None],
    ids=["cross-origin", "https-to-http", "same-origin"],
)
@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_and_the_token_never_follows_it(fake, code, target):
    """F22-A: urllib's default handler copied Authorization into the redirected request."""
    start = f"{pp.API}/repos/o/r/branches/main"
    target = target or f"{pp.API}/repositories/1/branches/main"
    h = fake({start: (code, b"", target), target: (200, b"{}", None)})
    with pytest.raises(pp.Fail, match=rf"GET /repos/o/r/branches/main: refused an HTTP {code}"):
        pp.call(TOKEN, "GET", "/repos/o/r/branches/main")
    assert [u for u, _ in h.seen] == [start]


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_without_a_location_is_refused_too(fake, code):
    """Overseer F3 on #273: urllib turns a 3xx with no Location into a plain HTTPError
    before redirect_request runs, so the refusal must sit in the status handlers."""
    start = f"{pp.API}/repos/o/r/branches/main"
    h = fake({start: (code, b"", None)})
    with pytest.raises(pp.Fail, match=rf"GET /repos/o/r/branches/main: refused an HTTP {code}"):
        pp.call(TOKEN, "GET", "/repos/o/r/branches/main")
    assert [u for u, _ in h.seen] == [start]


def test_an_http_error_keeps_its_status_and_detail(fake):
    fake({f"{pp.API}/x": (404, b"Not Found", None)})
    with pytest.raises(pp.Fail, match=r"^GET /x: HTTP 404: Not Found$"):
        pp.call(TOKEN, "GET", "/x")


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (
            b"<html>\r\n<h1>Bad gateway</h1>\n\tupstream\n</html>\n",
            "<html> <h1>Bad gateway</h1> upstream </html>",
        ),
        (b"", "(empty body)"),
    ],
    ids=["multiline", "empty"],
)
def test_an_http_error_detail_is_one_line(fake, body, detail):
    """Overseer F2 on #273: a multiline error body made a multiline diagnostic."""
    fake({f"{pp.API}/x": (502, body, None)})
    with pytest.raises(pp.Fail) as e:
        pp.call(TOKEN, "GET", "/x")
    assert str(e.value) == f"GET /x: HTTP 502: {detail}"


def test_a_multiline_transport_reason_is_one_line(monkeypatch):
    class Boom:
        def open(self, req, timeout=None):
            raise urllib.error.URLError("name lookup\nfailed")

    monkeypatch.setattr(pp, "_OPENER", Boom())
    with pytest.raises(pp.Fail) as e:
        pp.call(TOKEN, "GET", "/x")
    assert str(e.value) == "GET /x: request failed: name lookup failed"


@pytest.mark.parametrize(
    ("exc", "expect"),
    [
        (urllib.error.URLError("timed out"), "request failed: timed out"),
        (TimeoutError("read timed out"), "request failed: TimeoutError"),
        (ConnectionResetError(), "request failed: ConnectionResetError"),
    ],
    ids=["url-error", "timeout", "reset"],
)
def test_a_transport_failure_is_a_named_failure(monkeypatch, exc, expect):
    class Boom:
        def open(self, req, timeout=None):
            raise exc

    monkeypatch.setattr(pp, "_OPENER", Boom())
    with pytest.raises(pp.Fail) as e:
        pp.call(TOKEN, "POST", "/repos/o/r/git/refs", {"ref": "x"})
    assert str(e.value) == f"POST /repos/o/r/git/refs: {expect}"


def test_main_exits_1_without_a_traceback_when_the_first_lookup_fails(monkeypatch, capsys):
    """F22-B: a transport failure in the source-branch lookup escaped main as a traceback."""

    class Boom:
        def open(self, req, timeout=None):
            raise urllib.error.URLError("timed out")

    monkeypatch.setattr(pp, "_OPENER", Boom())
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    err = capsys.readouterr().err
    assert err == "error: GET /repos/o/r/branches/feat: request failed: timed out\n"
    assert TOKEN not in err


def test_an_http_error_whose_body_fails_to_read_is_still_a_named_failure(monkeypatch):
    class Body(io.BytesIO):
        def read(self, *a):
            raise TimeoutError("body stalled")

    class Boom:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", None, Body())

    monkeypatch.setattr(pp, "_OPENER", Boom())
    with pytest.raises(pp.Fail, match=r"^GET /x: HTTP 502: \(no body\)$"):
        pp.call(TOKEN, "GET", "/x")


def test_a_response_that_is_not_json_is_a_named_failure(fake):
    fake({f"{pp.API}/x": (200, b"<html>captive portal</html>", None)})
    with pytest.raises(pp.Fail, match=r"^GET /x: the response is not JSON$"):
        pp.call(TOKEN, "GET", "/x")


# The workflows that send a token to the API carry their own copy of the refusal (#249).
WORKFLOWS = [".github/workflows/deploy.yml", ".github/workflows/promotion-source.yml"]


def _no_redirect_class(workflow: str):
    text = (ROOT / workflow).read_text()
    m = re.search(r"^( *)class NoRedirect\(.*?(?=^\1\S)", text, re.M | re.S)
    assert m, f"{workflow}: no NoRedirect class"
    ns = {"sys": sys, "urllib": urllib}
    exec(textwrap.dedent(m.group(0)), ns)  # nosec B102 # this repo's own workflow code
    return text, ns["NoRedirect"]


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("location", [True, False], ids=["with-location", "no-location"])
@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_each_token_workflow_refuses_redirects(workflow, location, code):
    """A redirect exits at once, before the retry loop's URLError handler can retry it;
    without a Location urllib would otherwise raise a plain HTTPError (overseer F3, #273)."""
    text, cls = _no_redirect_class(workflow)
    assert "urlopen(" not in text
    assert "build_opener(NoRedirect)" in text
    assert text.count("opener.open(req, timeout=30)") == 1

    start, target = "https://api.github.com/a", "https://elsewhere.example/b"
    h = FakeHTTPS({start: (code, b"", target if location else None), target: (200, b"{}", None)})
    opener = urllib.request.build_opener(cls)
    opener.add_handler(h)
    req = urllib.request.Request(start, headers={"Authorization": f"Bearer {TOKEN}"})
    with pytest.raises(SystemExit, match=f"refused an HTTP {code} redirect"):
        opener.open(req, timeout=30)
    assert [u for u, _ in h.seen] == [start]
