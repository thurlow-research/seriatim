#!/usr/bin/env python3
"""Fail a pull request that changes the CI definition (#469). Standard library only.

Run by .github/workflows/ci-change-gate.yml on `pull_request_target`, which GitHub runs from
`main` and never from the pull request, so the pull request can't edit the gate to pass. The
script reads only the event values in the environment and the pull request's file list from
the REST API. It checks nothing out and runs nothing from the pull request.

    API_URL         the REST API root (https only)
    REPO            owner/name
    PR_NUMBER       the pull request number (digits)
    CHANGED_FILES   the pull request's file count, from the event (digits)
    HEAD_SHA        the pull request's head commit, from the event (40 hex digits)
    GH_TOKEN        the workflow token (contents: read, pull-requests: read)

Two checks, either of which fails the pull request:
  * the file list: a file counts when its path, or the path it was renamed from, is under a
    protected prefix (case ignored). It names the files, but it is not tied to one commit, and
    a merge that undoes a CI change can leave a file out of it;
  * the trees: the pull request's test-merge commit must have the head commit as its second
    parent, and its `.github` and `tools/ci` trees must equal its first parent's, by SHA. This
    is what the merge would change, whatever the list says.
Both fail closed: an API error, an answer of the wrong shape, a list shorter than the event's
count or at GitHub's 3000-file cap, or a test-merge commit that is missing, stale or in conflict
(after a few retries) all fail it.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable

PROTECTED = (".github/", "tools/ci/")
PER_PAGE = 100
MAX_PAGES = 30  # GitHub lists at most 3000 files of a pull request
CAP = PER_PAGE * MAX_PAGES
MAX_BODY = 8 * 1024 * 1024
LISTED = 20  # paths named in the failure
MERGE_TRIES = 6  # GitHub computes the test-merge commit after a push, and may be late
MERGE_WAIT = 5.0  # seconds between tries
TREES = ((".github",), ("tools", "ci"))  # the protected directories, as tree paths

Fetch = Callable[[str], object]


class ApiError(OSError):
    """The API answered with an error status."""


def protected(path: object) -> bool:
    return isinstance(path, str) and path.casefold().startswith(PROTECTED)


def changed_paths(files: object) -> list[str]:
    """The protected paths among a file listing, naming each once and in order."""
    if not isinstance(files, list):
        raise ValueError("not a list")
    found: list[str] = []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            raise ValueError("a file entry has no name")
        for key in ("filename", "previous_filename"):
            path = entry.get(key)
            if protected(path) and path not in found:
                found.append(str(path))
    return found


def sha_of(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("not a commit SHA")
    return value


def commit_of(fetch: Fetch, base_url: str, sha: str) -> tuple[str, list[str]]:
    """(tree SHA, parent SHAs) of a commit."""
    data = fetch(f"{base_url}/git/commits/{sha}")
    if not isinstance(data, dict) or not isinstance(data.get("tree"), dict):
        raise ValueError("not a commit")
    parents = data.get("parents")
    if not isinstance(parents, list) or not all(isinstance(p, dict) for p in parents):
        raise ValueError("not a commit")
    return sha_of(data["tree"].get("sha")), [sha_of(p.get("sha")) for p in parents]


def entry_of(fetch: Fetch, base_url: str, tree: str, name: str) -> str | None:
    """The SHA of the entry called name in a tree, or None when there is none. A name that is
    not a directory gives a marker no directory can equal."""
    data = fetch(f"{base_url}/git/trees/{tree}")
    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        raise ValueError("not a tree")
    if data.get("truncated"):
        raise ValueError("tree listing truncated")
    for item in data["tree"]:
        if isinstance(item, dict) and item.get("path") == name:
            return sha_of(item.get("sha")) if item.get("type") == "tree" else "not-a-directory"
    return None


def dir_of(fetch: Fetch, base_url: str, tree: str, parts: tuple[str, ...]) -> str | None:
    """The SHA of the directory at parts below a tree (None when it is absent)."""
    sha: str | None = tree
    for part in parts:
        if sha is None or sha == "not-a-directory":
            return sha
        sha = entry_of(fetch, base_url, sha, part)
    return sha


def changed_trees(
    fetch: Fetch, base_url: str, number: str, head: str, sleep: Callable[[float], None]
) -> list[str]:
    """The protected directories the pull request's test-merge commit changes. Raises
    ValueError when no up-to-date test-merge commit is found."""
    for attempt in range(MERGE_TRIES):
        if attempt:
            sleep(MERGE_WAIT)
        pr = fetch(f"{base_url}/pulls/{number}")
        if not isinstance(pr, dict):
            raise ValueError("not a pull request")
        merge = pr.get("merge_commit_sha")
        if pr.get("mergeable") is not True or not isinstance(merge, str):
            continue  # not computed yet, or in conflict
        tree, parents = commit_of(fetch, base_url, sha_of(merge))
        if len(parents) != 2 or parents[1] != head:
            continue  # a test-merge commit of an older head
        base_tree, _ = commit_of(fetch, base_url, parents[0])
        found = []
        for parts in TREES:
            if dir_of(fetch, base_url, tree, parts) != dir_of(fetch, base_url, base_tree, parts):
                found.append("/".join(parts) + "/")
        return found
    raise ValueError("no up-to-date test-merge commit")


USER_AGENT = "seriatim-ci-change-gate"


def reason(exc: Exception) -> str:
    """What to print of a failure: the status of our own ApiError, else only the type, so no
    text from an answer or a path reaches the log."""
    return str(exc) if isinstance(exc, ApiError) else type(exc).__name__


def request(url: str, token: str) -> object:
    """GET url (https, no redirects) as JSON."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("not an https URL")
    conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=30)
    try:
        target = parts.path + ("?" + parts.query if parts.query else "")
        conn.request(
            "GET",
            target,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,  # the API refuses a request without one (403)
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        reply = conn.getresponse()
        body = reply.read(MAX_BODY + 1)
        if not 200 <= reply.status < 300:  # a redirect is an error too: the token goes nowhere else
            raise ApiError(f"HTTP {reply.status}")
        if len(body) > MAX_BODY:
            raise ValueError("answer too large")
        return json.loads(body)
    finally:
        conn.close()


def gate(
    env: dict[str, str], fetch: Fetch, sleep: Callable[[float], None] = time.sleep
) -> tuple[int, list[str]]:
    """(exit code, output lines) for one pull request."""
    api, repo = env.get("API_URL", ""), env.get("REPO", "")
    number, count = env.get("PR_NUMBER", ""), env.get("CHANGED_FILES", "")
    if not (api.startswith("https://") and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)):
        return 1, ["::error::the API root or the repository is not usable"]
    if not (re.fullmatch(r"[0-9]{1,9}", number) and re.fullmatch(r"[0-9]{1,9}", count)):
        return 1, ["::error::the pull request number or its file count is not usable"]
    if not re.fullmatch(r"[0-9a-f]{40}", env.get("HEAD_SHA", "")):
        return 1, ["::error::the head commit is not usable"]
    if int(count) == 0:  # GitHub may send 0 before it has computed the diff
        return 1, ["::error::the event reports no changed files; failing closed"]
    if int(count) >= CAP:
        return 1, [f"::error::the pull request changes {CAP} or more files; review it by hand"]
    found: list[str] = []
    seen = 0
    try:
        for page in range(1, MAX_PAGES + 1):
            url = f"{api}/repos/{repo}/pulls/{number}/files?per_page={PER_PAGE}&page={page}"
            files = fetch(url)
            found += [p for p in changed_paths(files) if p not in found]
            seen += len(files) if isinstance(files, list) else 0
            if not isinstance(files, list) or len(files) < PER_PAGE:
                break
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return 1, [f"::error::the file list can't be read ({reason(exc)}); failing closed"]
    if seen < int(count):  # a short list may hide a CI file
        return 1, ["::error::the file list is shorter than the pull request's; failing closed"]
    try:
        trees = changed_trees(fetch, f"{api}/repos/{repo}", number, env["HEAD_SHA"], sleep)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return 1, [f"::error::the merge can't be checked ({reason(exc)}); failing closed"]
    if not found and not trees:
        return 0, ["no CI file is changed"]
    lines = [f"::error::this pull request changes {len(found) or len(trees)} CI path(s)"]
    # ascii(): a file name may hold a newline, and must not start a workflow command
    lines += [f"::error::  {ascii(p)}" for p in found[:LISTED]]
    if len(found) > LISTED:
        lines.append(f"::error::  and {len(found) - LISTED} more")
    if trees and not found:
        lines += [
            f"::error::  {t} differs in the merge, which the file list does not show" for t in trees
        ]
    lines.append("::error::a maintainer must review it and merge it with the ruleset bypass")
    return 1, lines


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("::error::no token")
        return 1
    code, lines = gate(dict(os.environ), lambda url: request(url, token))
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
