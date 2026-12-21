#!/usr/bin/env python3
"""Build a ppe promotion (SPEC REQ-70): promote/ppe-<sha12> plus a pull request into ppe.

The promotion commit P has exactly the source head S's tree, with the ppe tip T as its
first parent and S as its second (the git-data API equivalent of
`git commit-tree S^{tree} -p T -p S`). While T is still the ppe tip it is the merge base,
so merging the pull request gives ppe exactly S's tree, whatever was on ppe before. If ppe
has moved, the promotion is out of date: promotion-source refuses it, and running this
again rebuilds it on the new tip.

Usage:  GH_TOKEN=... promote-ppe.py --repo OWNER/NAME --source BRANCH [--dry-run]

GH_TOKEN must belong to an identity whose pushes trigger workflows (a GitHub App
installation token, not a workflow's GITHUB_TOKEN), so that promotion-source runs. The
token is read from the environment only, and never printed or written anywhere.
Standard library only.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TOKEN_RE = re.compile(r"^[!-~]+$")  # visible ASCII: a header-safe value, redactable as is
URL_RE = re.compile(r"^https://[!-~]+$")


class Fail(Exception):
    """A named failure. `status` is the HTTP status of an error response, carried apart
    from the diagnostic text (#273 F9), so that text can never read as a status."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _Redirect(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect (#249): urllib's default handler copies the Authorization
    header into the redirected request, whatever its origin or scheme. The status
    handlers themselves refuse, so a redirect without a Location is refused too."""

    def http_error_302(self, req, fp, code, msg, headers):
        fp.close()
        raise _Redirect(code)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirect)


_OPENER = _build_opener()


def _diagnostic(text: str, token: str) -> str:
    """Upstream text made safe for stderr (#273 F6): the credential is redacted before the
    text is joined onto one line and cut to 300 characters, so no part of it survives."""
    if token:
        text = text.replace(token, "[redacted]")
    return " ".join(text.split())[:300]


def call(token: str, method: str, path: str, body: dict | None = None, *, expect: type = dict):
    """One API call. The response must be a JSON document of type `expect` (#273 F5):
    every operation here reads an object, except the pull request search, a list."""
    if not API.startswith("https://"):  # urlopen would also accept file: and custom schemes
        raise Fail("GITHUB_API_URL must be an https:// URL")
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"{API}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with _OPENER.open(req, timeout=30) as r:  # nosec B310 # API is checked https
            raw = r.read()
    except _Redirect as e:
        raise Fail(
            f"{method} {path}: refused an HTTP {e.code} redirect "
            "(the token goes only to GITHUB_API_URL)"
        ) from None
    except urllib.error.HTTPError as e:
        try:
            detail = _diagnostic(e.read().decode(errors="replace"), token) or "(empty body)"
        except (OSError, http.client.HTTPException):  # the error body itself failed
            detail = "(no body)"
        raise Fail(f"{method} {path}: HTTP {e.code}: {detail}", status=e.code) from None
    except urllib.error.URLError as e:
        reason = _diagnostic(str(e.reason), token)
        raise Fail(f"{method} {path}: request failed: {reason}") from None
    except (OSError, http.client.HTTPException) as e:  # timeouts, resets, short reads
        raise Fail(f"{method} {path}: request failed: {type(e).__name__}") from None
    # Every call here expects a JSON document; an empty 200 would leave the caller
    # indexing None, so it is a named failure like any other non-JSON response.
    if not raw.strip():
        raise Fail(f"{method} {path}: the response is empty")
    try:
        doc = json.loads(raw)
    except ValueError:  # a 200 that isn't JSON, e.g. a proxy's HTML page
        raise Fail(f"{method} {path}: the response is not JSON") from None
    except RecursionError:  # nested past the decoder's limit (#273 F8)
        raise Fail(f"{method} {path}: the response is nested too deeply") from None
    if not isinstance(doc, expect):
        raise Fail(f"{method} {path}: the response is not a JSON {_KIND[expect]}")
    return doc


_KIND = {dict: "object", list: "array"}


def _sha(value: object, what: str) -> str:
    """A commit or tree SHA from a response, checked before it is used (#273 F7)."""
    if not (isinstance(value, str) and SHA_RE.fullmatch(value)):
        raise Fail(f"{what} is not a 40-hex-digit SHA")
    return value


def _get(doc: object, *keys: str) -> object:
    """doc[k1][k2]..., or None when any level is missing or not an object."""
    for k in keys:
        if not isinstance(doc, dict):
            return None
        doc = doc.get(k)
    return doc


def github_tree(token: str, repo: str, ref: str) -> str | None:
    tree = call(token, "GET", f"/repos/{repo}/git/trees/{urllib.parse.quote(ref, safe='')}")
    if tree.get("truncated"):
        raise Fail(f"tree listing for {ref} is truncated")
    entries = tree["tree"]
    if not isinstance(entries, list):
        raise Fail(f"tree listing for {ref} has no list of entries")
    for e in entries:
        if e["path"] == ".github" and e["type"] == "tree":
            # Compared to decide whether the writes go ahead, so checked like the rest.
            return _sha(e.get("sha"), f"the .github tree of {ref}")
    return None


def _is_url(value: object) -> bool:
    """A usable https link (#273 F10): a host and no whitespace or control character, so
    `https://` alone, or `https:///x`, is not one."""
    if not isinstance(value, str) or not URL_RE.fullmatch(value):
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port  # raises ValueError on a port that is not a number in range
        if port == 0 or parts.netloc.endswith(":"):  # urlsplit passes port 0 and an empty one
            return False
        return parts.scheme == "https" and bool(parts.hostname)
    except ValueError:  # a malformed authority, such as an unclosed [ or a bad port
        return False


def ref_sha(token: str, repo: str, branch: str) -> str | None:
    """The branch's commit SHA, or None only when the lookup is a real HTTP 404."""
    try:
        ref = call(token, "GET", f"/repos/{repo}/git/ref/heads/{branch}")
    except Fail as e:
        if e.status == 404:
            return None
        raise
    return _sha(_get(ref, "object", "sha"), f"the ref lookup for {branch}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--source", required=True, help="a branch of this repository")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if not API.startswith("https://"):
        print("GITHUB_API_URL must be an https:// URL", file=sys.stderr)
        return 2
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("GH_TOKEN is empty", file=sys.stderr)
        return 2
    if not TOKEN_RE.fullmatch(token):  # http.client would raise with the token in its message
        print(
            "GH_TOKEN must be visible ASCII: no space, control or non-ASCII character",
            file=sys.stderr,
        )
        return 2
    if not REPO_RE.fullmatch(a.repo) or not BRANCH_RE.fullmatch(a.source) or ".." in a.source:
        print("bad --repo or --source", file=sys.stderr)
        return 2
    if a.source in ("ppe", "prod") or a.source.startswith("promote/"):
        print(
            "the source must be a working branch or main, not ppe, prod or promote/*",
            file=sys.stderr,
        )
        return 2

    repo = a.repo
    try:
        # Every lookup field a write uses is checked here, before any write (#273 F7).
        src = call(token, "GET", f"/repos/{repo}/branches/{urllib.parse.quote(a.source, safe='')}")
        s_sha = _sha(_get(src, "commit", "sha"), f"the commit of branch {a.source}")
        s_tree = _sha(_get(src, "commit", "commit", "tree", "sha"), f"the tree of {a.source}")
        ppe = call(token, "GET", f"/repos/{repo}/branches/ppe")
        t_sha = _sha(_get(ppe, "commit", "sha"), "the commit of branch ppe")

        # promotion-source refuses this anyway; fail early with a clear message.
        main_github = github_tree(token, repo, "main")
        if main_github is None:
            raise Fail("main has no .github tree")
        if github_tree(token, repo, s_sha) != main_github:
            raise Fail(".github/ differs from main's; merge workflow changes to main first")

        branch = f"promote/ppe-{s_sha[:12]}"
        print(f"source {a.source} at {s_sha}; ppe at {t_sha}; branch {branch}")
        if a.dry_run:
            return 0

        owner = repo.split("/")[0]
        open_prs = call(
            token,
            "GET",
            f"/repos/{repo}/pulls?state=open&base=ppe"
            f"&head={urllib.parse.quote(owner + ':' + branch, safe='')}",
            expect=list,
        )
        # Checked here, before any write, though html_url is only read after them.
        if not all(isinstance(x, dict) and _is_url(x.get("html_url")) for x in open_prs):
            raise Fail(
                "the open pull request search returned an entry without a usable https html_url"
            )
        existing = ref_sha(token, repo, branch)
        if existing and open_prs:
            parents = call(token, "GET", f"/repos/{repo}/git/commits/{existing}").get("parents")
            if not isinstance(parents, list):
                raise Fail(f"the commit lookup for {branch} has no list of parents")
            parents = [_sha(_get(x, "sha"), f"a parent of {branch}") for x in parents]
            if parents and parents[0] == t_sha:
                print(f"already open and current: {open_prs[0]['html_url']}")
                return 0

        # From here on, each write's result is checked as it arrives, and a bad one names
        # the write, since that write has already been applied.
        p = call(
            token,
            "POST",
            f"/repos/{repo}/git/commits",
            {
                "message": f"Promote {a.source} ({s_sha[:12]}) to ppe\n\nSource: {s_sha}\n",
                "tree": s_tree,
                "parents": [t_sha, s_sha],
            },
        )
        p_sha = _sha(p.get("sha"), f"the commit POST /repos/{repo}/git/commits created")
        if existing:
            # Rebuild on the current ppe tip (only the App may update promote/**).
            write = ("PATCH", f"/repos/{repo}/git/refs/heads/{branch}")
            ref = call(token, *write, {"sha": p_sha, "force": True})
        else:
            write = ("POST", f"/repos/{repo}/git/refs")
            ref = call(token, *write, {"ref": f"refs/heads/{branch}", "sha": p_sha})
        if _get(ref, "object", "sha") != p_sha:
            raise Fail(f"{' '.join(write)} did not report {branch} at the new commit")
        if open_prs:
            print(f"rebuilt on ppe {t_sha[:12]}: {open_prs[0]['html_url']}")
            return 0
        pr = call(
            token,
            "POST",
            f"/repos/{repo}/pulls",
            {
                "title": f"Promote {a.source} ({s_sha[:12]}) to ppe",
                "head": branch,
                "base": "ppe",
                "body": (
                    f"Promotion built by `deploy/promote-ppe.py` (SPEC REQ-70).\n\n"
                    f"- source branch: `{a.source}`\n- source commit: `{s_sha}`\n"
                    f"- ppe tip: `{t_sha}`\n- promotion commit: `{p_sha}` "
                    f"(tree equals the source's)\n\n"
                    f"Merging deploys this tree to PPE, after a clean wipe of the PPE "
                    f"project."
                ),
            },
        )
        url = pr.get("html_url")
        if not _is_url(url):
            raise Fail(
                f"POST /repos/{repo}/pulls opened a pull request but returned no usable https "
                f"html_url"
            )
        print(f"opened {url}")
        return 0
    except Fail as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except (KeyError, IndexError, TypeError, AttributeError):  # a lookup field's shape
        print("error: an API response did not have the expected shape", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
