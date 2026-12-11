"""Tests for the promotion builder's HTTP client, deploy/promote-ppe.py (SPEC REQ-70; #249).

Offline: a fake HTTPS handler stands in for the network, placed ahead of urllib's own in the
builder's real opener, so the redirect policy under test is the one the builder ships.
"""

from __future__ import annotations

import email.message
import importlib.util
import io
import json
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


@pytest.mark.parametrize(
    ("body", "expect"),
    [
        (b"null", "GET /repos/o/r/branches/feat: the response is not a JSON object"),
        (b"[]", "GET /repos/o/r/branches/feat: the response is not a JSON object"),
        (b"{}", "an API response did not have the expected shape"),
    ],
    ids=["null", "list", "object"],
)
def test_main_exits_1_when_the_first_lookup_has_the_wrong_shape(
    fake, monkeypatch, capsys, body, expect
):
    """Self-review on #273's fix round: valid JSON of the wrong shape escaped main."""
    fake({f"{pp.API}/repos/o/r/branches/feat": (200, body, None)})
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    assert capsys.readouterr().err == f"error: {expect}\n"


def test_call_accepts_the_shape_it_expects(fake):
    fake({f"{pp.API}/x": (200, b"[]", None)})
    assert pp.call(TOKEN, "GET", "/x", expect=list) == []
    fake({f"{pp.API}/x": (200, b"{}", None)})
    with pytest.raises(pp.Fail, match=r"^GET /x: the response is not a JSON array$"):
        pp.call(TOKEN, "GET", "/x", expect=list)


S_SHA = "1" * 40
T_SHA = "2" * 40


def _promotion(tree_main: bytes, prs: bytes = b"[]") -> dict:
    """Lookups up to the open-PR search, with no write URL in the table. The fake records
    each URL before looking it up, so a test's `seen` check catches any write attempt."""
    a = pp.API
    tree_ok = b'{"tree": [{"path": ".github", "type": "tree", "sha": "g"}]}'
    return {
        f"{a}/repos/o/r/branches/feat": (
            200,
            b'{"commit": {"sha": "%s", "commit": {"tree": {"sha": "t"}}}}' % S_SHA.encode(),
            None,
        ),
        f"{a}/repos/o/r/branches/ppe": (200, b'{"commit": {"sha": "%s"}}' % T_SHA.encode(), None),
        f"{a}/repos/o/r/git/trees/main": (200, tree_main, None),
        f"{a}/repos/o/r/git/trees/{S_SHA}": (200, tree_ok, None),
        f"{a}/repos/o/r/pulls?state=open&base=ppe&head=o%3Apromote%2Fppe-{S_SHA[:12]}": (
            200,
            prs,
            None,
        ),
    }


@pytest.mark.parametrize(
    ("tree", "expect"),
    [
        (b"[]", "GET /repos/o/r/git/trees/main: the response is not a JSON object"),
        (b'{"tree": {}}', "tree listing for main has no list of entries"),
        (b'{"tree": "x"}', "tree listing for main has no list of entries"),
    ],
    ids=["list", "entries-object", "entries-string"],
)
def test_a_wrong_shaped_tree_lookup_is_a_one_line_exit(fake, monkeypatch, capsys, tree, expect):
    """Overseer F5 on #273: a tree lookup returning [] escaped main as AttributeError."""
    fake(_promotion(tree))
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    assert capsys.readouterr().err == f"error: {expect}\n"


@pytest.mark.parametrize(
    ("prs", "expect"),
    [
        (b"{}", "{url}: the response is not a JSON array"),
        (b"null", "{url}: the response is not a JSON array"),
        (b'"x"', "{url}: the response is not a JSON array"),
        (b"[{}]", "the open pull request search returned an entry without an html_url"),
        (b"[null]", "the open pull request search returned an entry without an html_url"),
        (
            b'[{"html_url": 1}]',
            "the open pull request search returned an entry without an html_url",
        ),
    ],
    ids=["object", "null", "string", "item-empty", "item-null", "item-url-not-text"],
)
def test_a_wrong_shaped_pr_search_stops_before_any_write(fake, monkeypatch, capsys, prs, expect):
    """Overseer F5 on #273: an open-PR search returning {} read as "no PRs", and the
    builder went on to write the promotion."""
    tree_ok = b'{"tree": [{"path": ".github", "type": "tree", "sha": "g"}]}'
    h = fake(_promotion(tree_ok, prs))
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    url = f"GET /repos/o/r/pulls?state=open&base=ppe&head=o%3Apromote%2Fppe-{S_SHA[:12]}"
    assert capsys.readouterr().err == "error: " + expect.format(url=url) + "\n"
    assert all("/pulls?" in u or "/branches/" in u or "/git/trees/" in u for u, _ in h.seen)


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


@pytest.mark.parametrize(
    "body",
    [
        f"bad credentials Bearer {TOKEN}".encode(),
        ("x" * 290 + TOKEN).encode(),  # the cut at 300 would leave a prefix of it
        f"{TOKEN}\n{TOKEN}".encode(),
    ],
    ids=["inline", "at-the-cut", "repeated"],
)
def test_an_http_error_detail_never_carries_the_token(fake, body):
    """Overseer F6 on #273: an upstream error body echoing the credential reached stderr."""
    fake({f"{pp.API}/x": (401, body, None)})
    with pytest.raises(pp.Fail) as e:
        pp.call(TOKEN, "GET", "/x")
    assert TOKEN[:8] not in str(e.value)
    assert "[redacted]" in str(e.value)


def test_a_transport_reason_never_carries_the_token(monkeypatch, capsys):
    """Overseer F6 on #273: transport reasons are copied into the diagnostic too."""

    class Boom:
        def open(self, req, timeout=None):
            raise urllib.error.URLError(f"proxy refused {req.get_header('Authorization')}")

    monkeypatch.setattr(pp, "_OPENER", Boom())
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    err = capsys.readouterr().err
    assert err == (
        "error: GET /repos/o/r/branches/feat: request failed: proxy refused Bearer [redacted]\n"
    )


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


@pytest.mark.parametrize("token", [f"{TOKEN}\n", f"{TOKEN} x", f"{TOKEN}\x7f"])
def test_a_token_that_is_not_a_header_value_is_refused_before_any_request(
    monkeypatch, capsys, token
):
    """Self-review on #273's F5/F6 round: http.client raised ValueError with the token in
    it, which main printed as a traceback."""

    class Boom:
        def open(self, req, timeout=None):
            raise AssertionError("no request may be made")

    monkeypatch.setattr(pp, "_OPENER", Boom())
    monkeypatch.setenv("GH_TOKEN", token)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 2
    assert capsys.readouterr().err == "GH_TOKEN has whitespace or a non-printable character\n"


@pytest.mark.parametrize("sha", ["abc", "G" * 40, None], ids=["short", "not-hex", "null"])
def test_a_branch_sha_that_is_not_40_hex_stops_the_builder(fake, monkeypatch, capsys, sha):
    """Self-review on #273's F5/F6 round: API SHAs went unchecked into paths and output."""
    table = _promotion(b"{}")
    src = f"{pp.API}/repos/o/r/branches/feat"
    table[src] = (
        200,
        json.dumps({"commit": {"sha": sha, "commit": {"tree": {"sha": "t"}}}}).encode(),
        None,
    )
    h = fake(table)
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setattr(sys, "argv", ["promote-ppe.py", "--repo", "o/r", "--source", "feat"])
    assert pp.main() == 1
    err = capsys.readouterr().err
    assert err == "error: a branch lookup returned a commit SHA that is not 40 hex digits\n"
    assert [u for u, _ in h.seen] == [src, f"{pp.API}/repos/o/r/branches/ppe"]
