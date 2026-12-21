"""Tests for the self-hosted routing guard and its watchdog (#458; TD-slice-1 Appendix B)."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import re
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("runner_route", ROOT / "tools/ci/runner_route.py")
assert spec is not None and spec.loader is not None
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)

LABEL, GROUP, ORG = "engsys-example", "engsys-example", "example-org"

ENV = {
    "EVENT_NAME": "push",
    "REF": "refs/heads/main",
    "PROTECTED": "true",
    "ATTEMPT": "1",
    "DEFAULT_BRANCH": "main",
    "ACTOR": "Maintainer",
    "TRIGGERING_ACTOR": "maintainer",
    "OPERATORS": "maintainer, worker-app[bot],proxy-app[bot]",
    "LABEL": LABEL,
    "GROUP": GROUP,
    "ORG": ORG,
    "TOKEN": "t",
}


def runner(status: Any = "online", busy: Any = False, labels: Any = (LABEL,)) -> Any:
    return {"status": status, "busy": busy, "labels": [{"name": n} for n in labels]}


class Api:
    """The fake API: callable like the guard's fetch, and it keeps the paths it was asked."""

    def __init__(self, fetch: Any, seen: list[str]) -> None:
        self.fetch, self.seen = fetch, seen

    def __call__(self, path: str) -> Any:
        return self.fetch(path)


def api(runners: Any, groups: Any = None, *, group_id: Any = 7) -> Any:
    """A fake of the two endpoints the guard reads."""
    if groups is None:
        groups = [{"id": group_id, "name": GROUP}]
    seen: list[str] = []

    def fetch(path: Any) -> Any:
        seen.append(path)
        if path.startswith(f"/orgs/{ORG}/actions/runner-groups?"):
            return {"runner_groups": groups}
        if path.startswith(f"/orgs/{ORG}/actions/runner-groups/{group_id}/runners?"):
            return {"runners": runners}
        raise AssertionError(path)

    return Api(fetch, seen)


def http_error(code: Any) -> Any:
    return urllib.error.HTTPError("https://x", code, "boom", Message(), io.BytesIO(b""))


def target(env: Any = ENV, fetch: Any = None, **change: Any) -> Any:
    e = {**env, **change}
    return route.decide(e, fetch or api([runner()]))[0]


def test_an_online_idle_runner_in_the_group_routes_to_self_hosted() -> None:
    fetch = api([runner()])
    assert route.decide(ENV, fetch)[0] == "self-hosted"
    assert fetch.seen[0].startswith(f"/orgs/{ORG}/actions/runner-groups?")


@pytest.mark.parametrize(
    "runners",
    [
        [],
        [runner(status="offline")],
        [runner(busy=True)],
        [runner(labels=("other",))],
        [runner(labels=())],
        [runner(status="offline"), runner(busy=True), runner(labels=("other",))],
        [{"status": "online", "busy": False}],  # no labels at all
        [{"status": "online", "busy": None, "labels": [{"name": LABEL}]}],  # busy unknown
    ],
)
def test_no_online_idle_runner_with_the_label_routes_to_hosted(runners: Any) -> None:
    assert target(fetch=api(runners)) == "hosted"


def test_one_ready_runner_among_others_is_enough() -> None:
    assert (
        target(fetch=api([runner(busy=True), runner(status="offline"), runner()])) == "self-hosted"
    )


def test_a_protocol_error_in_the_reply_routes_to_hosted_and_cancels_nothing() -> None:
    import http.client

    def fetch(path: Any) -> None:
        raise http.client.IncompleteRead(b"")

    assert route.decide(ENV, fetch)[0] == "hosted"
    assert watch([http.client.BadStatusLine("x")])[:2] == (0, False)


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422, 500, 502, 503])
def test_an_api_error_status_routes_to_hosted(code: Any) -> None:
    def fetch(path: Any) -> None:
        raise http_error(code)

    target_, why = route.decide(ENV, fetch)
    assert target_ == "hosted"
    assert "HTTPError" in why and "boom" not in why


@pytest.mark.parametrize(
    "boom", [urllib.error.URLError("down"), TimeoutError("slow"), ConnectionResetError()]
)
def test_a_network_failure_routes_to_hosted(boom: Any) -> None:
    def fetch(path: Any) -> None:
        raise boom

    assert route.decide(ENV, fetch)[0] == "hosted"


@pytest.mark.parametrize(
    "answer",
    [None, [], "x", {}, {"runner_groups": None}, {"runner_groups": [1]}, {"runner_groups": "x"}],
)
def test_a_malformed_answer_routes_to_hosted(answer: Any) -> None:
    assert route.decide(ENV, lambda path: answer)[0] == "hosted"


def test_a_missing_or_empty_token_routes_to_hosted_and_asks_nothing() -> None:
    def fetch(path: Any) -> None:
        raise AssertionError("the API must not be asked without a token")

    for env in ({k: v for k, v in ENV.items() if k != "TOKEN"}, {**ENV, "TOKEN": ""}):
        assert route.decide(env, fetch)[0] == "hosted"


@pytest.mark.parametrize(
    "change",
    [
        {"EVENT_NAME": "pull_request"},
        {"EVENT_NAME": "pull_request_target"},
        {"EVENT_NAME": "schedule"},
        {"EVENT_NAME": ""},
        {"REF": "refs/heads/other"},
        {"REF": "refs/pull/1/merge"},
        {"REF": "refs/tags/main"},
        {"REF": "refs/heads/main2"},
        {"PROTECTED": "false"},  # GitHub says the branch is not protected
        {"PROTECTED": ""},
        {"PROTECTED": "True"},
        {"DEFAULT_BRANCH": ""},
        {"DEFAULT_BRANCH": "trunk"},
        {"LABEL": ""},
        {"LABEL": "bad label"},
        {"LABEL": "x\nruns-on=evil"},
        {"GROUP": ""},
        {"GROUP": "a/b"},
        {"ORG": ""},
        {"ORG": "a/b"},
        {"OPERATORS": ""},
        {"ACTOR": "stranger"},
        {"ACTOR": ""},
        {"TRIGGERING_ACTOR": "stranger"},  # a re-run by someone who is no operator
        {"TRIGGERING_ACTOR": ""},
        {"ACTOR": "maintainer-two"},  # a prefix of an operator is not one
        {"API_URL": "http://api.example.invalid"},
    ],
)
def test_every_other_case_routes_to_hosted_and_asks_nothing(change: Any) -> None:
    def fetch(path: Any) -> None:
        raise AssertionError("the API must not be asked")

    assert route.decide({**ENV, **change}, fetch)[0] == "hosted"


def test_only_a_push_may_route_to_self_hosted_in_phase_1() -> None:
    assert target(EVENT_NAME="push") == "self-hosted"
    assert target(EVENT_NAME="workflow_dispatch") == "hosted"


def test_operator_names_are_case_insensitive_and_a_bad_entry_only_shrinks_the_set() -> None:
    assert route.operators("A, b[bot] ,c d,,e/f,-g") == {"a", "b[bot]"}
    assert target(ACTOR="MAINTAINER", TRIGGERING_ACTOR="Worker-App[bot]") == "self-hosted"


def test_the_group_must_exist_exactly_once_and_have_an_integer_id() -> None:
    runners = [runner()]
    assert target(fetch=api(runners, groups=[])) == "hosted"
    two = [{"id": 7, "name": GROUP}, {"id": 8, "name": GROUP}]
    assert target(fetch=api(runners, groups=two)) == "hosted"
    assert target(fetch=api(runners, groups=[{"id": "7", "name": GROUP}])) == "hosted"
    elsewhere = [{"id": 9, "name": "other"}, {"id": 7, "name": GROUP}]
    assert target(fetch=api(runners, groups=elsewhere)) == "self-hosted"


def test_the_runner_list_is_read_in_pages_and_too_many_pages_is_an_error() -> Any:
    full = [runner(busy=True)] * route.PAGE

    def paged(path: Any) -> Any:
        if "runner-groups?" in path:
            return {"runner_groups": [{"id": 7, "name": GROUP}]}
        page = int(path.rsplit("page=", 1)[1])
        return {"runners": full if page == 1 else [runner()]}

    assert route.decide(ENV, paged)[0] == "self-hosted"  # ready runner on page 2

    def endless(path: Any) -> Any:
        if "runner-groups?" in path:
            return {"runner_groups": [{"id": 7, "name": GROUP}]}
        return {"runners": full}

    assert route.decide(ENV, endless)[0] == "hosted"


def outputs(path: Any) -> Any:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_the_guard_writes_its_outputs_and_never_echoes_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    env = {**ENV, "GITHUB_OUTPUT": str(out)}
    assert route.route(env, api([runner()])) == 0
    got = outputs(out)
    assert got["target"] == "self-hosted"
    # the group and the label, no default `self-hosted` label (the runner has none)
    assert json.loads(got["runs-on"]) == {"group": GROUP, "labels": [LABEL]}
    assert got["attempt"] == "1"
    out.write_text("")
    assert route.route({**env, "OPERATORS": "nobody"}, api([runner()])) == 0
    got = outputs(out)
    assert got["target"] == "hosted" and json.loads(got["runs-on"]) == ["ubuntu-latest"]
    out.write_text("")
    route.route({**env, "ATTEMPT": "1; evil"}, api([runner()]))  # never copied unchecked
    assert outputs(out)["attempt"] == ""
    assert route.route({k: v for k, v in env.items() if k != "GITHUB_OUTPUT"}) == 1
    assert "Maintainer" not in capsys.readouterr().out


# -- the watchdog


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps = 0

    def now(self) -> Any:
        return self.t

    def sleep(self, s: Any) -> None:
        self.t += s
        self.sleeps += 1


WATCH = {
    "REPOSITORY": "example-org/example",
    "RUN_ID": "42",
    "JOB_NAME": "mutation-shard-selfhosted",
    "TOKEN": "t",
    "WAIT_SECONDS": "100",
    "INTERVAL_SECONDS": "20",
}


def watch(statuses: Any, env: Any = WATCH) -> Any:
    """statuses: what the jobs API says on each poll (a status, None for no such job, or an
    exception to raise). Returns (exit code, cancelled?, polls)."""
    clock = Clock()
    polls: list[Any] = []
    cancelled: list[int] = []

    def fetch(path: Any) -> Any:
        assert path.startswith("/repos/example-org/example/actions/runs/42/jobs?")
        i = min(len(polls), len(statuses) - 1)
        polls.append(statuses[i])
        s = statuses[i]
        if isinstance(s, Exception):
            raise s
        jobs = [{"name": "other", "status": "in_progress"}]
        if s is not None:
            jobs.append({"name": WATCH["JOB_NAME"], "status": s})
        return {"jobs": jobs}

    rc = route.watch(env, fetch, lambda: cancelled.append(1), clock.sleep, clock.now)
    return rc, bool(cancelled), len(polls)


def test_a_job_in_any_waiting_state_is_still_waiting_and_an_unknown_one_is_not_cancelled() -> None:
    for state in ("pending", "waiting", "requested"):
        assert watch([state]) == (1, True, 6)
    assert watch(["somethingnew"]) == (0, False, 1)  # a state we don't know: no cancel
    assert watch(["queued", "somethingnew"])[:2] == (0, False)


def test_the_watchdog_ends_quietly_when_the_job_starts() -> None:
    assert watch(["queued", "queued", "in_progress"]) == (0, False, 3)
    assert watch(["in_progress"]) == (0, False, 1)
    assert watch(["completed"]) == (0, False, 1)


def test_the_watchdog_cancels_the_run_when_the_job_stays_queued() -> None:
    rc, cancelled, polls = watch(["queued"])
    assert (rc, cancelled) == (1, True)
    assert polls == 6  # at 0, 20, 40, 60, 80 and 100 seconds


def test_a_failed_cancel_request_says_so_and_does_not_promise_a_clean_rerun(
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dict(WATCH)

    def fetch(path: str) -> object:
        return {"jobs": [{"name": WATCH["JOB_NAME"], "status": "queued"}]}

    def refuse() -> None:
        raise route.ApiError("HTTP 503")

    clock = Clock()
    rc = route.watch(env, fetch, refuse, clock.sleep, clock.now)
    refused = capsys.readouterr().out.splitlines()
    clock = Clock()
    assert route.watch(env, fetch, lambda: None, clock.sleep, clock.now) == 1
    accepted = capsys.readouterr().out.splitlines()
    assert rc == 1
    # the shared opening line, then a different instruction: check and cancel by hand, not rerun
    assert refused[0] == accepted[0]
    assert refused[1:] != accepted[1:] and len(refused) == 3 and len(accepted) == 4


def test_the_watchdog_cancels_only_on_seeing_the_job_queued() -> None:
    assert watch([None]) == (0, False, 6)  # no such job yet: nothing to judge
    assert watch([urllib.error.URLError("down")])[:2] == (0, False)
    assert watch([http_error(500)])[:2] == (0, False)
    assert watch(["queued", http_error(500)])[:2] == (0, False)  # the last look failed
    assert watch(["queued", "queued", "queued", "queued", "queued", "queued"])[:2] == (1, True)


@pytest.mark.parametrize(
    "change",
    [
        {"REPOSITORY": "no-slash"},
        {"REPOSITORY": "a/b/../c"},
        {"RUN_ID": "4x"},
        {"RUN_ID": ""},
        {"JOB_NAME": ""},
        {"TOKEN": ""},
        {"API_URL": "http://api.example.invalid"},
    ],
)
def test_the_watchdog_refuses_bad_inputs_and_cancels_nothing(change: Any) -> None:
    rc, cancelled, polls = watch(["queued"], {**WATCH, **change})
    assert (rc, cancelled, polls) == (1, False, 0)


def test_main_takes_one_known_command(monkeypatch: pytest.MonkeyPatch) -> None:
    assert route.main(["nonsense"]) == 2
    assert route.main([]) == 2
    monkeypatch.setattr(route, "route", lambda env: 17)
    monkeypatch.setattr(route, "watch", lambda env: 23)
    assert route.main(["route"]) == 17
    assert route.main(["watch"]) == 23


class Reply:
    def __init__(self, status: int) -> None:
        self.status = status

    def read(self, limit: int) -> bytes:
        return b'{"ok": true}'


class FakeConn:
    """Stands in for http.client.HTTPSConnection: records the request, answers with a status."""

    seen: list[tuple[object, ...]] = []
    status = 200

    def __init__(self, host: str, port: int | None = None, timeout: float | None = None) -> None:
        self.target = (host, port, timeout)

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        self.seen.append((*self.target, method, path, headers["Authorization"]))

    def getresponse(self) -> Reply:
        return Reply(FakeConn.status)

    def close(self) -> None:
        pass


def test_the_api_client_sends_the_token_to_an_https_host_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FakeConn.seen = []
    FakeConn.status = 200
    monkeypatch.setattr(route.http.client, "HTTPSConnection", FakeConn)
    assert route.api_fetch("https://api.example.invalid", "tok")("/x") == {"ok": True}
    route.post("https://api.example.invalid/base/", "tok", "/cancel")
    assert FakeConn.seen[0] == (
        "api.example.invalid",
        None,
        route.API_TIMEOUT,
        "GET",
        "/x",
        "Bearer tok",
    )
    assert FakeConn.seen[1][3:5] == ("POST", "/base/cancel")
    for bad in ("http://api.example.invalid", "api.example.invalid", "https://", "file:///x"):
        with pytest.raises(ValueError):
            route.api_fetch(bad, "tok")("/x")
    assert len(FakeConn.seen) == 2  # a refused URL opens no connection


@pytest.mark.parametrize("status", [199, 301, 401, 404, 500])
def test_a_status_that_is_not_a_success_is_an_error(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    FakeConn.seen = []
    FakeConn.status = status
    monkeypatch.setattr(route.http.client, "HTTPSConnection", FakeConn)
    with pytest.raises(route.ApiError):
        route.api_fetch("https://api.example.invalid", "tok")("/x")
    assert route.decide(ENV, route.api_fetch("https://api.example.invalid", "tok"))[0] == "hosted"


# -- the workflow's conditions, which the routing guarantees rest on

import itertools  # noqa: E402

import yaml  # type: ignore[import-untyped]  # noqa: E402

JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def condition(
    name: Any,
    plan: Any = "success",
    guard: Any = "success",
    target: Any = "",
    attempt: Any = "1",
    run_attempt: Any = 1,
    shards: Any = "[1]",
    event: Any = "push",
) -> Any:
    """The job's `if:`, evaluated over the results and outputs it would see. The GitHub
    expression is read as Python: && and ||, `!cancelled()` true (nothing was cancelled),
    format('{0}', x) as str(x), and a needs lookup as a dictionary one."""
    needs = {
        "mutation-plan": {"result": plan, "outputs": {"shards": shards}},
        "runner-guard": {
            "result": guard,
            "outputs": {"target": target, "attempt": attempt},
        },
    }
    text = str(JOBS[name]["if"])
    text = re.sub(r"needs\.([\w-]+)\.result", r"N['\1']['result']", text)
    text = re.sub(r"needs\.([\w-]+)\.outputs\.(\w+)", r"N['\1']['outputs']['\2']", text)
    text = text.replace("&&", " and ").replace("||", " or ").replace("!cancelled()", "True")
    text = re.sub(r"!(?!=)", " not ", text)
    text = text.replace("github.run_attempt", "RUN_ATTEMPT").replace("github.event_name", "EVENT")
    text = re.sub(r"format\('\{0\}', (\w+)\)", r"str(\1)", text)
    return bool(
        walk(
            ast.parse(text.strip(), mode="eval").body,
            {"N": needs, "RUN_ATTEMPT": run_attempt, "EVENT": event},
        )
    )


def walk(node: ast.AST, names: dict[str, object]) -> object:
    """Evaluate the small subset of Python the workflow's conditions translate to: and, or,
    not, ==, !=, subscripts, constants, names and str(). Anything else is an error."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id == "True":
            return True
        return names[node.id]
    if isinstance(node, ast.Subscript):
        return walk(node.value, names)[walk(node.slice, names)]  # type: ignore[index]
    if isinstance(node, ast.BoolOp):
        values = [walk(v, names) for v in node.values]
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not walk(node.operand, names)
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = walk(node.left, names), walk(node.comparators[0], names)
        if isinstance(node.ops[0], ast.Eq):
            return left == right
        if isinstance(node.ops[0], ast.NotEq):
            return left != right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str":
        return str(walk(node.args[0], names))
    raise AssertionError(ast.dump(node))


GUARD_STATES = [
    {"guard": g, "target": t, "attempt": a, "plan": p, "shards": sh}
    for g, t, a, p, sh in itertools.product(
        ("success", "failure", "cancelled", "skipped"),
        ("", "hosted", "self-hosted", "junk"),
        ("", "1", "2", "x"),
        ("success", "failure", "skipped"),
        ("[1]", "[]"),
    )
]


def test_the_two_shard_jobs_never_both_run_and_the_hosted_one_is_the_default() -> None:
    for st in GUARD_STATES:
        hosted = condition("mutation-shard", run_attempt=2, **st)
        own = condition("mutation-shard-selfhosted", run_attempt=2, **st)
        watch_ = condition("mutation-shard-watchdog", run_attempt=2, **st)
        assert not (hosted and own), st
        assert watch_ == own, st  # the watchdog watches exactly when the self-hosted job runs
        runs = st["plan"] == "success" and st["shards"] != "[]"
        if runs:  # a plan with shards: one of the two runs, whatever the guard did
            assert hosted != own, st
        else:
            assert not hosted and not own, st


def test_only_a_successful_guard_answer_for_this_attempt_runs_the_self_hosted_job() -> None:
    for st in GUARD_STATES:
        own = condition("mutation-shard-selfhosted", run_attempt=2, **st)
        answered = (
            st["guard"] == "success" and st["target"] == "self-hosted" and st["attempt"] == "2"
        )
        assert own == (answered and st["plan"] == "success" and st["shards"] != "[]"), st
    # a re-run keeps an earlier attempt's answer: it must not send the job to the runner
    assert condition("mutation-shard-selfhosted", target="self-hosted", attempt="1", run_attempt=1)
    assert not condition(
        "mutation-shard-selfhosted", target="self-hosted", attempt="1", run_attempt=2
    )
    assert condition("mutation-shard", target="self-hosted", attempt="1", run_attempt=2)


def test_a_failed_guard_job_runs_the_hosted_matrix_even_with_an_output_left_behind() -> None:
    for guard in ("failure", "cancelled", "skipped"):
        for target, attempt in (("", ""), ("self-hosted", "1")):
            assert condition("mutation-shard", guard=guard, target=target, attempt=attempt)
            assert not condition("mutation-shard-selfhosted", guard=guard, target=target)


def test_the_jobs_wire_the_guard_and_the_merge_together() -> None:
    assert JOBS["mutation-shard-selfhosted"]["needs"] == ["mutation-plan", "runner-guard"]
    assert JOBS["mutation-shard-watchdog"]["needs"] == ["mutation-plan", "runner-guard"]
    assert JOBS["mutation-shard"]["needs"] == ["mutation-plan", "runner-guard"]
    both = ["mutation-plan", "mutation-shard", "mutation-shard-selfhosted"]
    assert JOBS["mutation"]["needs"] == JOBS["mutation-report"]["needs"] == both
    assert JOBS["mutation"]["if"] == "always()"
    assert "runner-guard" not in JOBS["ci"]["needs"]
    assert JOBS["mutation-shard-selfhosted"]["timeout-minutes"] == 45
    assert JOBS["mutation-shard-watchdog"]["permissions"] == {
        "contents": "read",
        "actions": "write",
    }
    assert JOBS["runner-guard"]["runs-on"] == "ubuntu-latest"  # hosted: nothing runs unguarded


def test_each_path_reads_its_own_artifact_and_the_names_do_not_overlap() -> None:
    import fnmatch

    for name in ("mutation", "mutation-report"):
        steps = JOBS[name]["steps"]
        by_name = {st.get("with", {}).get("name"): st for st in steps if "with" in st}
        by_pattern = {st["with"].get("pattern"): st for st in steps if "with" in st}
        assert "mutation-shards-selfhosted" in by_name
        assert "mutation-shard-*" in by_pattern
        assert "mutation-shard-selfhosted" in by_name["mutation-shards-selfhosted"]["if"]
        assert "needs.mutation-shard.result" in by_pattern["mutation-shard-*"]["if"]
        assert "selfhosted" not in by_pattern["mutation-shard-*"]["if"]
    uploads = [
        st["with"]["name"]
        for st in JOBS["mutation-shard-selfhosted"]["steps"]
        if st.get("uses", "").startswith("actions/upload-artifact")
    ]
    assert uploads[0] == "mutation-shards-selfhosted"
    assert not fnmatch.fnmatch(uploads[0], "mutation-shard-*")


def test_the_survivor_report_reads_only_the_selected_routes_artifact() -> None:
    import fnmatch

    steps = [
        st
        for st in JOBS["mutation-report"]["steps"]
        if "survivors" in str(st.get("with", {}).get("pattern", st.get("with", {}).get("name")))
        and st["with"].get("path", "").endswith("/survivors")
    ]
    by_route = {st["with"].get("pattern") or st["with"].get("name"): st for st in steps}
    assert set(by_route) == {"mutation-survivors-[0-9]*", "mutation-survivors-selfhosted"}
    # a rerun that left both routes' artifacts in the run: each pattern keeps to its own
    assert not fnmatch.fnmatch("mutation-survivors-selfhosted", "mutation-survivors-[0-9]*")
    assert fnmatch.fnmatch("mutation-survivors-3", "mutation-survivors-[0-9]*")
    assert "needs.mutation-shard.result" in by_route["mutation-survivors-[0-9]*"]["if"]
    assert (
        "needs.mutation-shard-selfhosted.result" in by_route["mutation-survivors-selfhosted"]["if"]
    )


def test_the_guard_asks_for_a_token_on_a_push_only_and_for_the_one_permission() -> None:
    steps = {st.get("id"): st for st in JOBS["runner-guard"]["steps"]}
    assert "if" not in steps["app"]  # the whole job is push-only, below
    assert JOBS["runner-guard"]["if"].endswith("== 'push'")
    assert JOBS["runner-guard"]["environment"] == "runner-probe"  # holds the key, `main` only
    assert steps["app"]["continue-on-error"] is True  # no secret: the hosted matrix
    perms = {k: v for k, v in steps["app"]["with"].items() if k.startswith("permission-")}
    assert perms == {"permission-organization-self-hosted-runners": "read"}
    env = steps["route"]["env"]
    assert env["PROTECTED"].endswith("github.ref_protected }}")
    assert env["TRIGGERING_ACTOR"].endswith("github.triggering_actor }}")
    assert env["ACTOR"].endswith("github.actor }}")


def test_a_pull_request_never_reaches_the_runner_or_the_watchdog() -> None:
    for st in GUARD_STATES:
        assert not condition("mutation-shard-selfhosted", run_attempt=2, event="pull_request", **st)
        assert not condition("mutation-shard-watchdog", run_attempt=2, event="pull_request", **st)
        runs = st["plan"] == "success" and st["shards"] != "[]"
        assert condition("mutation-shard", run_attempt=2, event="pull_request", **st) == runs


def test_the_hosted_matrix_keeps_its_status_function() -> None:
    """Without it a skipped guard (a pull request) would skip the matrix with it: GitHub
    applies success() to every needed job when an `if:` names no status function."""
    assert "!cancelled()" in str(JOBS["mutation-shard"]["if"])
