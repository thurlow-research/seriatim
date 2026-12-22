#!/usr/bin/env python3
"""Routing of the mutation shards to the self-hosted runner, and its watchdog (#458).
Standard library only.

    runner_route.py route      # the guard job: writes target= and runs-on= to GITHUB_OUTPUT
    runner_route.py watch      # the watchdog job

The guard runs on a GitHub-hosted runner, so no self-hosted job starts without it. It answers
`self-hosted` only when every condition below holds, and `hosted` in every other case,
including any error: it never routes to a runner that may not take the job.

- the event is a push to the repository's default branch, and GitHub says that branch is
  protected (pull requests: phase 2);
- the runner label and the runner group are set, and well formed;
- the actor and the actor who triggered this run (a re-run changes it) are both operators;
- there is an App token (a fork or Dependabot run has none: its secrets are empty);
- GitHub's API lists, in that organisation runner group, a runner with the label that is
  online and not busy.

The token belongs to a GitHub App with only the organisation permission "Self-hosted
runners: read". The reason for each answer is a fixed string; no value from the environment
or the API is echoed.

The watchdog cancels the run when the self-hosted job is still queued after the deadline: the
runner went away after the guard looked. It cancels only on seeing the job queued; an API
error never cancels.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path

EVENTS = frozenset({"push"})
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
GROUP_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?")
OWNER_RE = LABEL_RE
HOSTED = ["ubuntu-latest"]
NET_ERRORS = (
    http.client.HTTPException,
    OSError,
    ValueError,
    KeyError,
    TypeError,
)
STARTED = frozenset({"in_progress", "completed"})
WAITING = frozenset({"queued", "pending", "waiting", "requested"})
PAGE = 100
MAX_PAGES = 5
API_TIMEOUT = 15
MAX_BODY = 4_000_000

Fetch = Callable[[str], object]


def operators(raw: str) -> frozenset[str]:
    """The comma-separated logins; GitHub logins are not case sensitive. A malformed entry is
    dropped, so a typo can only shrink the set."""
    names = (x.strip() for x in raw.split(","))
    return frozenset(x.lower() for x in names if LOGIN_RE.fullmatch(x))


class ApiError(OSError):
    """The API answered with a status that is not a success."""


def request(base: str, token: str, method: str, path: str) -> bytes:
    """One HTTPS request to the API, the body of a 2xx answer. `base` must be an https URL
    with a host; the connection is made to that host alone."""
    url = urllib.parse.urlsplit(base)
    if url.scheme != "https" or not url.hostname:
        raise ValueError("the API URL is not https")
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=API_TIMEOUT)
    try:
        conn.request(
            method,
            url.path.rstrip("/") + path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "seriatim-ci",
            },
        )
        reply = conn.getresponse()
        body = reply.read(MAX_BODY)
        if not 200 <= reply.status < 300:
            raise ApiError(f"the API answered {reply.status}")
        return body
    finally:
        conn.close()


def api_fetch(base: str, token: str) -> Fetch:
    def fetch(path: str) -> object:
        return json.loads(request(base, token, "GET", path))

    return fetch


def pages(fetch: Fetch, path: str, key: str) -> list[dict[str, object]]:
    """Every item of a paged list, up to MAX_PAGES; more than that is an error, not a guess."""
    items: list[dict[str, object]] = []
    for n in range(1, MAX_PAGES + 1):
        body = fetch(f"{path}?per_page={PAGE}&page={n}")
        batch = body[key] if isinstance(body, dict) else None  # type: ignore[index]
        if not isinstance(batch, list) or not all(isinstance(x, dict) for x in batch):
            raise ValueError("unexpected API answer")
        items += batch
        if len(batch) < PAGE:
            return items
    raise ValueError("too many pages")


def runner_ready(fetch: Fetch, org: str, group: str, label: str) -> bool:
    groups = [
        g
        for g in pages(fetch, f"/orgs/{org}/actions/runner-groups", "runner_groups")
        if g.get("name") == group
    ]
    if len(groups) != 1 or type(groups[0].get("id")) is not int:
        return False
    runners = pages(
        fetch, f"/orgs/{org}/actions/runner-groups/{groups[0]['id']}/runners", "runners"
    )
    for r in runners:
        names = r.get("labels")
        if not isinstance(names, list):
            continue
        if (
            r.get("status") == "online"
            and r.get("busy") is False
            and any(isinstance(x, dict) and x.get("name") == label for x in names)
        ):
            return True
    return False


def decide(env: Mapping[str, str], fetch: Fetch | None = None) -> tuple[str, str]:
    """(target, reason): `self-hosted` or `hosted`, and why. fetch is the API (tests give one);
    by default it is built from the token."""
    get = env.get
    if get("EVENT_NAME") not in EVENTS:
        return "hosted", "the event is not a push"
    default = get("DEFAULT_BRANCH", "")
    if not default or get("REF") != f"refs/heads/{default}" or get("PROTECTED") != "true":
        return "hosted", "not the protected default branch"
    label, group, org = get("LABEL", ""), get("GROUP", ""), get("ORG", "")
    if not (LABEL_RE.fullmatch(label) and GROUP_RE.fullmatch(group) and OWNER_RE.fullmatch(org)):
        return "hosted", "the runner label or group is unset or malformed"
    ops = operators(get("OPERATORS", ""))
    actors = {get("ACTOR", "").lower(), get("TRIGGERING_ACTOR", "").lower()}
    if not actors <= ops:  # an empty login is never an operator
        return "hosted", "the actor or the re-run actor is not an operator"
    token = get("TOKEN", "")
    if not token:
        return "hosted", "no token to ask the API with"
    base = get("API_URL", "https://api.github.com")
    if not base.startswith("https://"):
        return "hosted", "the API URL is not https"
    try:
        ready = runner_ready(fetch or api_fetch(base, token), org, group, label)
    except NET_ERRORS as e:
        return "hosted", f"the runner API failed ({type(e).__name__})"
    if not ready:
        return "hosted", "no online, idle runner with the label in the group"
    return "self-hosted", "an online, idle runner with the label is in the group"


def write_outputs(target: str, group: str, label: str, attempt: str, path: Path) -> None:
    """`runs-on` names the runner group and the label, as the runner group authorises jobs and
    a runner registered without the default labels has no `self-hosted` one. `attempt` is the
    run attempt this answer is for: "re-run failed jobs" keeps this job's old answer, so the
    jobs that use it run only in the attempt that was routed."""
    runs_on = {"group": group, "labels": [label]} if target == "self-hosted" else HOSTED
    with path.open("a", encoding="utf-8") as f:
        f.write(f"target={target}\nruns-on={json.dumps(runs_on)}\nattempt={attempt}\n")


def route(env: Mapping[str, str], fetch: Fetch | None = None) -> int:
    target, reason = decide(env, fetch)
    print(f"::notice::mutation shards go to {target}: {reason}")
    out = env.get("GITHUB_OUTPUT", "")
    if not out:
        print("::error::GITHUB_OUTPUT is not set")
        return 1
    attempt = env.get("ATTEMPT", "")
    write_outputs(
        target,
        env.get("GROUP", ""),
        env.get("LABEL", ""),
        attempt if attempt.isdigit() else "",
        Path(out),
    )
    return 0


def post(base: str, token: str, path: str) -> None:
    request(base, token, "POST", path)


def watch(
    env: Mapping[str, str],
    fetch: Fetch | None = None,
    cancel: Callable[[], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> int:
    """0 once the job has left the queue (or if the API can't be read); 1 after cancelling."""
    repo, run = env.get("REPOSITORY", ""), env.get("RUN_ID", "")
    job, token = env.get("JOB_NAME", ""), env.get("TOKEN", "")
    if not (re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and run.isdigit() and job and token):
        print("::error::the watchdog's inputs are missing or malformed")
        return 1
    base = env.get("API_URL", "https://api.github.com")
    if not base.startswith("https://"):
        print("::error::the API URL is not https")
        return 1
    wait, every = int(env.get("WAIT_SECONDS", "600")), int(env.get("INTERVAL_SECONDS", "20"))
    get = fetch or api_fetch(base, token)
    stop = cancel or (lambda: post(base, token, f"/repos/{repo}/actions/runs/{run}/cancel"))
    deadline = now() + wait
    queued = False
    while True:
        try:
            jobs = pages(get, f"/repos/{repo}/actions/runs/{run}/jobs", "jobs")
            mine = [j for j in jobs if j.get("name") == job]
            states = [j.get("status") for j in mine]
            queued = bool(mine) and all(x in WAITING for x in states)
            if mine and not queued:
                print(f"::notice::{job} left the queue")
                return 0
        except NET_ERRORS as e:
            queued = False  # cancel only on seeing it queued
            print(f"::warning::the jobs API failed ({type(e).__name__})")
        if now() >= deadline:
            break
        sleep(every)
    if not queued:
        print("::warning::the watchdog could not see the job's state; it cancels nothing")
        return 0
    print(f"::error::{job} was not picked up within {wait} s; cancelling the run.")
    try:
        stop()
    except NET_ERRORS as e:
        print(f"::error::the cancel request failed ({type(e).__name__}); the job may be queued.")
        print("::error::Check the run's state and cancel it by hand before you re-run it.")
        return 1
    print("::error::The cancel request was accepted. Use 'Re-run all jobs': the guard then looks")
    print("::error::again, and sends the shards to the hosted runners while the self-hosted one")
    print("::error::is gone or busy.")
    return 1


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in ("route", "watch"):
        print("usage: runner_route.py route|watch", file=sys.stderr)
        return 2
    return route(os.environ) if args[0] == "route" else watch(os.environ)


if __name__ == "__main__":
    sys.exit(main())
