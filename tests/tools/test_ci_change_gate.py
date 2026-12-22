"""Tests for the CI change gate (#469; SPEC §7.9)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ci_change_gate", ROOT / "tools/ci/ci_change_gate.py")
assert spec is not None and spec.loader is not None
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

HEAD = "a" * 40
MERGE, BASE = "b" * 40, "c" * 40
ENV = {
    "API_URL": "https://api.example.invalid",
    "REPO": "example-org/example-repo",
    "PR_NUMBER": "7",
    "CHANGED_FILES": "2",
    "HEAD_SHA": HEAD,
}
NOSLEEP: list[float] = []


def entry(path: str, previous: str | None = None) -> dict[str, str]:
    return (
        {"filename": path}
        if previous is None
        else {"filename": path, "previous_filename": previous}
    )


def sha(char: str) -> str:
    return char * 40


class World:
    """A fake of the REST API: the pull request's file pages, its test-merge commit and the
    trees below it and below its base. By default nothing under `.github` or `tools/ci` differs."""

    def __init__(self, files: list[Any] | None = None) -> None:
        self.files: list[Any] = files if files is not None else [entry("docs/a.md")]
        self.urls: list[str] = []
        self.late = 0  # answers "not computed yet" this many times first
        self.mergeable: object = True
        self.merge_parents = [BASE, HEAD]
        self.merge_sha: object = MERGE
        self.truncated = False
        self.fail_on = ""
        # root trees: merge side and base side, each with a .github and a tools directory
        self.roots: dict[str, list[dict[str, str]]] = {
            sha("1"): [
                {"path": ".github", "type": "tree", "sha": sha("5")},
                {"path": "tools", "type": "tree", "sha": sha("7")},
                {"path": "docs", "type": "tree", "sha": sha("9")},
            ],
            sha("2"): [
                {"path": ".github", "type": "tree", "sha": sha("5")},
                {"path": "tools", "type": "tree", "sha": sha("7")},
                {"path": "docs", "type": "tree", "sha": sha("8")},  # docs differ: not protected
            ],
            sha("7"): [
                {"path": "ci", "type": "tree", "sha": sha("3")},
                {"path": "other", "type": "tree", "sha": sha("4")},
            ],
        }
        self.merge_tree, self.base_tree = sha("1"), sha("2")

    def set_entry(self, side: str, name: str, new: dict[str, str] | None) -> None:
        tree = self.roots[self.merge_tree if side == "merge" else self.base_tree]
        tree[:] = [e for e in tree if e["path"] != name]
        if new is not None:
            tree.append(new)

    def __call__(self, url: str) -> object:
        self.urls.append(url)
        if self.fail_on and self.fail_on in url:
            raise OSError("boom")
        tail = url.split("/repos/example-org/example-repo", 1)[1]
        if tail.startswith("/pulls/7/files"):
            page = int(url.rsplit("page=", 1)[1])
            return self.files[(page - 1) * gate.PER_PAGE : page * gate.PER_PAGE]
        if tail == "/pulls/7":
            if self.late:
                self.late -= 1
                return {"mergeable": None, "merge_commit_sha": None}
            return {"mergeable": self.mergeable, "merge_commit_sha": self.merge_sha}
        if tail == f"/git/commits/{MERGE}":
            return {
                "tree": {"sha": self.merge_tree},
                "parents": [{"sha": p} for p in self.merge_parents],
            }
        if tail == f"/git/commits/{BASE}":
            return {"tree": {"sha": self.base_tree}, "parents": []}
        if tail.startswith("/git/trees/"):
            key = tail.rsplit("/", 1)[1]
            return {"tree": self.roots[key], "truncated": self.truncated}
        raise AssertionError(f"unexpected request {tail}")


def run(
    files: list[Any] | None = None, world: World | None = None, **env: str
) -> tuple[int, list[str]]:
    w = world or World(files)
    count = str(len(w.files))
    return gate.gate({**ENV, "CHANGED_FILES": count, **env}, w, NOSLEEP.append)  # type: ignore[no-any-return]


def file_urls(world: World) -> list[str]:
    return [u for u in world.urls if "/files?" in u]


def test_a_pull_request_with_no_ci_file_passes() -> None:
    code, lines = run([entry("node/seriatim_node/app.py"), entry("docs/SPEC.md")])
    assert code == 0 and not any(line.startswith("::error::") for line in lines)


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/CODEOWNERS",
        ".github/workflows/deeper/new.yml",
        "tools/ci/mutation.py",
        "tools/ci/sub/dir/x.py",
    ],
)
def test_a_changed_ci_file_fails_and_is_named(path: str) -> None:
    code, lines = run([entry("docs/SPEC.md"), entry(path)])
    assert code == 1
    assert all(line.startswith("::error::") for line in lines)
    assert any(path in line for line in lines)


@pytest.mark.parametrize(
    "path",
    [
        ".github-extra/x.yml",
        "tools/cix/x.py",
        "tools/ci",  # a file of that name, not the directory
        "docs/.github/x.yml",
        "docs/tools/ci/x.py",
        "tools/other/ci/x.py",
        ".githubx",
    ],
)
def test_a_path_that_only_looks_like_a_ci_path_passes(path: str) -> None:
    assert run([entry(path)])[0] == 0


def test_a_file_moved_out_of_a_ci_path_still_fails_on_its_old_name() -> None:
    code, lines = run([entry("docs/moved.yml", previous=".github/workflows/ci.yml")])
    assert code == 1 and any(".github/workflows/ci.yml" in line for line in lines)


def test_a_file_moved_into_a_ci_path_fails_on_its_new_name() -> None:
    code, lines = run([entry("tools/ci/new.py", previous="docs/old.py")])
    assert code == 1 and any("tools/ci/new.py" in line for line in lines)


def test_a_rename_inside_the_ci_paths_names_each_path_once() -> None:
    code, lines = run([entry(".github/a.yml", previous=".github/b.yml")])
    named = [line for line in lines if "a.yml" in line or "b.yml" in line]
    assert code == 1 and len(named) == 2


def test_the_list_of_named_paths_is_capped_and_says_how_many_more() -> None:
    files = [entry(f"tools/ci/f{i}.py") for i in range(gate.LISTED + 5)]
    code, lines = run(files)
    named = [line for line in lines if "tools/ci/f" in line]
    assert code == 1 and len(named) == gate.LISTED
    assert any("5 more" in line for line in lines)


def test_a_ci_file_on_a_later_page_is_found() -> None:
    files: list[Any] = [entry(f"docs/f{i}.md") for i in range(250)] + [entry("tools/ci/late.py")]
    pages = World(files)
    code, lines = gate.gate({**ENV, "CHANGED_FILES": str(len(files))}, pages)
    assert code == 1 and any("tools/ci/late.py" in line for line in lines)
    assert len(file_urls(pages)) == 3  # 100, 100, 51: it stops at the short page


def test_a_ci_file_far_down_a_long_list_is_found_and_the_cap_is_githubs() -> None:
    assert gate.CAP == 3000  # GitHub lists at most 3000 files of a pull request
    files: list[Any] = [entry(f"docs/f{i}.md") for i in range(450)]
    files[420] = entry(".github/workflows/ci.yml")  # on page 5
    code, lines = run(files)
    assert code == 1 and any(".github/workflows/ci.yml" in line for line in lines)


def test_a_full_last_page_is_followed_by_one_more_request() -> None:
    files: list[Any] = [entry(f"docs/f{i}.md") for i in range(gate.PER_PAGE)]
    pages = World(files)
    code, _ = gate.gate({**ENV, "CHANGED_FILES": str(len(files))}, pages)
    assert code == 0 and len(file_urls(pages)) == 2


def test_a_list_shorter_than_the_event_says_fails_closed() -> None:
    code, lines = gate.gate({**ENV, "CHANGED_FILES": "5"}, World([entry("docs/a.md")]))
    assert code == 1 and lines[0].startswith("::error::")


def test_a_list_one_file_short_of_the_event_fails_closed() -> None:
    files = [entry("docs/a.md"), entry("docs/b.md")]
    assert gate.gate({**ENV, "CHANGED_FILES": "3"}, World(files))[0] == 1
    assert gate.gate({**ENV, "CHANGED_FILES": "2"}, World(files))[0] == 0  # the exact count passes


def test_a_pull_request_at_the_listing_cap_fails_closed_without_asking() -> None:
    pages = World([])
    code, lines = gate.gate({**ENV, "CHANGED_FILES": str(gate.CAP)}, pages)
    assert code == 1 and lines[0].startswith("::error::") and pages.urls == []


def test_an_api_error_fails_closed() -> None:
    def broken(url: str) -> object:
        raise gate.ApiError("HTTP 502")

    code, lines = gate.gate(ENV, broken)
    assert code == 1 and lines[0].startswith("::error::") and "HTTP 502" in lines[0]


def failing(error: Exception, at: str) -> Callable[[str], object]:
    """A fetch that lists two harmless files, then raises `error` for the URL ending `at`."""

    def fetch(url: str) -> object:
        if url.split("?")[0].endswith(at):
            raise error
        return [entry("a.py"), entry("b.py")]

    return fetch


@pytest.mark.parametrize("at", ["/files", "/pulls/7"])  # the file list, then the merge check
def test_only_an_api_error_shows_its_text_in_the_log_line(at: str) -> None:
    code, lines = gate.gate(ENV, failing(ValueError("text from an answer"), at))
    words = set(re.findall(r"\w+", lines[0]))
    assert code == 1 and "ValueError" in words and not words & {"text", "answer"}
    code, lines = gate.gate(ENV, failing(gate.ApiError("HTTP 502"), at))
    assert code == 1 and {"HTTP", "502"} <= set(re.findall(r"\w+", lines[0]))


@pytest.mark.parametrize("answer", [{"message": "x"}, "text", None, 3, [{"no": "name"}], [5]])
def test_an_answer_that_is_not_a_file_list_fails_closed(answer: object) -> None:
    code, lines = gate.gate(ENV, lambda url: answer)
    assert code == 1 and lines[0].startswith("::error::")


@pytest.mark.parametrize(
    "bad",
    [
        {"API_URL": "http://api.example.invalid"},
        {"API_URL": ""},
        {"REPO": "no-slash"},
        {"REPO": "a/b/c"},
        {"REPO": "a/b; rm"},
        {"PR_NUMBER": "7/../x"},
        {"PR_NUMBER": ""},
        {"CHANGED_FILES": "-1"},
        {"CHANGED_FILES": "x"},
    ],
)
def test_unusable_inputs_fail_without_a_request(bad: dict[str, str]) -> None:
    pages = World([])
    code, lines = gate.gate({**ENV, **bad}, pages)
    assert code == 1 and lines[0].startswith("::error::") and pages.urls == []


def test_the_request_urls_are_built_from_checked_parts() -> None:
    world = World()
    run(world=world)
    root = "https://api.example.invalid/repos/example-org/example-repo"
    assert world.urls[0] == f"{root}/pulls/7/files?per_page=100&page=1"
    assert all(u.startswith(root + "/") for u in world.urls)


def test_main_needs_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert gate.main() == 1
    assert capsys.readouterr().out.startswith("::error::")


def test_main_prints_the_result_and_returns_its_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key, value in {**ENV, "CHANGED_FILES": "1", "GH_TOKEN": "tok"}.items():
        monkeypatch.setenv(key, value)
    world = World([entry("tools/ci/x.py")])
    monkeypatch.setattr(gate, "request", lambda url, token: world(url))
    assert gate.main() == 1
    assert "tools/ci/x.py" in capsys.readouterr().out


class Reply:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self.body = status, body

    def read(self, amount: int = -1) -> bytes:
        return self.body[:amount] if amount >= 0 else self.body


class FakeConn:
    """Stands in for http.client.HTTPSConnection."""

    seen: list[tuple[Any, ...]] = []
    headers_seen: list[dict[str, str]] = []
    status = 200
    body = b"[]"

    def __init__(self, host: str, port: int | None = None, timeout: float | None = None) -> None:
        self.target = (host, port, timeout)

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        self.seen.append((*self.target, method, path, headers["Authorization"]))
        self.headers_seen.append(dict(headers))

    def getresponse(self) -> Reply:
        return Reply(FakeConn.status, FakeConn.body)

    def close(self) -> None:
        pass


def test_the_client_sends_the_token_to_one_https_host(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeConn.seen, FakeConn.status, FakeConn.body = [], 200, json.dumps([entry("a")]).encode()
    monkeypatch.setattr(gate.http.client, "HTTPSConnection", FakeConn)
    assert gate.request("https://api.example.invalid/x?page=1", "tok") == [{"filename": "a"}]
    assert FakeConn.seen == [
        ("api.example.invalid", None, 30, "GET", "/x?page=1", "Bearer tok"),
    ]
    with pytest.raises(ValueError):
        gate.request("http://api.example.invalid/x", "tok")
    assert len(FakeConn.seen) == 1  # the http URL was refused before any connection


def test_every_request_names_its_client(monkeypatch: pytest.MonkeyPatch) -> None:
    # GitHub's API answers 403 to a request without a User-Agent (#475); a fake that keeps
    # only the Authorization header let that through.
    FakeConn.seen, FakeConn.headers_seen = [], []
    FakeConn.status, FakeConn.body = 200, b"[]"
    monkeypatch.setattr(gate.http.client, "HTTPSConnection", FakeConn)
    gate.request("https://api.example.invalid/x", "tok")
    sent = {name.lower(): value for name, value in FakeConn.headers_seen[0].items()}
    assert sent.get("user-agent") == gate.USER_AGENT and gate.USER_AGENT.strip()


@pytest.mark.parametrize("status", [301, 302, 403, 404, 500])
def test_any_status_other_than_success_is_an_error_and_no_redirect_is_followed(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    FakeConn.seen, FakeConn.status, FakeConn.body = [], status, b"[]"
    monkeypatch.setattr(gate.http.client, "HTTPSConnection", FakeConn)
    with pytest.raises(gate.ApiError):
        gate.request("https://api.example.invalid/x", "tok")
    assert len(FakeConn.seen) == 1


def test_an_oversized_answer_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # valid JSON padded past the limit: only the size check can refuse it
    FakeConn.seen, FakeConn.status = [], 200
    FakeConn.body = b" " * (gate.MAX_BODY + 5) + b"[]"
    monkeypatch.setattr(gate.http.client, "HTTPSConnection", FakeConn)
    with pytest.raises(ValueError) as excinfo:
        gate.request("https://api.example.invalid/x", "tok")
    assert "large" in str(excinfo.value)
    FakeConn.body = b" " * (gate.MAX_BODY - 5) + b"[]"  # just under the limit is read
    assert gate.request("https://api.example.invalid/x", "tok") == []


# --- the trees of the test-merge commit ---------------------------------------------------


def test_a_ci_change_the_file_list_leaves_out_is_found_in_the_trees() -> None:
    world = World()  # the list shows only a doc, as when a merge undoes a CI change
    world.set_entry("merge", ".github", {"path": ".github", "type": "tree", "sha": sha("6")})
    code, lines = run(world=world)
    assert code == 1 and any(".github/" in line for line in lines)


def test_a_change_below_tools_ci_is_found_in_the_trees() -> None:
    world = World()
    world.roots[sha("1")] += [{"path": "x", "type": "tree", "sha": sha("0")}]  # unrelated entry
    world.set_entry("merge", "tools", {"path": "tools", "type": "tree", "sha": sha("e")})
    world.roots[sha("e")] = [
        {"path": "ci", "type": "tree", "sha": sha("f")},  # ci differs from the base's
        {"path": "other", "type": "tree", "sha": sha("4")},
    ]
    code, lines = run(world=world)
    assert code == 1 and any("tools/ci/" in line for line in lines)


def test_a_change_elsewhere_below_tools_is_not_a_ci_change() -> None:
    world = World()
    world.set_entry("merge", "tools", {"path": "tools", "type": "tree", "sha": sha("e")})
    world.roots[sha("e")] = [
        {"path": "ci", "type": "tree", "sha": sha("3")},  # the same ci tree
        {"path": "other", "type": "tree", "sha": sha("d")},  # another directory changed
    ]
    assert run(world=world)[0] == 0


def test_a_ci_directory_added_or_removed_in_the_merge_is_a_change() -> None:
    added = World()
    added.set_entry("base", ".github", None)
    assert run(world=added)[0] == 1
    removed = World()
    removed.set_entry("merge", ".github", None)
    assert run(world=removed)[0] == 1
    neither = World()
    neither.set_entry("merge", ".github", None)
    neither.set_entry("base", ".github", None)
    assert run(world=neither)[0] == 0


def test_a_ci_path_that_became_a_file_is_a_change() -> None:
    world = World()
    world.set_entry("merge", ".github", {"path": ".github", "type": "blob", "sha": sha("6")})
    assert run(world=world)[0] == 1


def test_a_tools_that_is_a_plain_file_on_both_sides_has_no_ci_directory_to_compare() -> None:
    world = World()
    blob = {"path": "tools", "type": "blob", "sha": sha("6")}
    world.set_entry("merge", "tools", blob)
    world.set_entry("base", "tools", blob)
    code, _ = run(world=world)
    assert code == 0  # not read as a tree (the fake has none under that SHA)


def test_the_test_merge_commit_is_waited_for_and_then_used() -> None:
    world = World()
    world.late = 3
    slept: list[float] = []
    code, _ = gate.gate({**ENV, "CHANGED_FILES": "1"}, world, slept.append)
    assert code == 0 and slept == [gate.MERGE_WAIT] * 3


@pytest.mark.parametrize(
    "setup",
    [
        lambda w: setattr(w, "mergeable", None),  # never computed
        lambda w: setattr(w, "mergeable", False),  # in conflict
        lambda w: setattr(w, "merge_sha", None),
        lambda w: setattr(w, "merge_parents", [BASE, "d" * 40]),  # a merge of an older head
        lambda w: setattr(w, "merge_parents", [BASE]),
        lambda w: setattr(w, "merge_parents", [HEAD, BASE]),  # the parents in the wrong order
    ],
)
def test_no_up_to_date_test_merge_commit_fails_closed_after_the_retries(setup: Any) -> None:
    world = World()
    setup(world)
    slept: list[float] = []
    code, lines = gate.gate({**ENV, "CHANGED_FILES": "1"}, world, slept.append)
    assert code == 1 and lines[0].startswith("::error::")
    assert len(slept) == gate.MERGE_TRIES - 1


@pytest.mark.parametrize("fail", ["/pulls/7?", "/git/commits/", "/git/trees/"])
def test_an_api_error_while_reading_the_merge_fails_closed(fail: str) -> None:
    world = World()
    world.fail_on = fail if fail != "/pulls/7?" else "/pulls/7"
    if fail == "/pulls/7?":
        world.files = [entry("docs/a.md")]
        original = world.__call__

        def only_the_pull(url: str) -> object:
            if url.endswith("/pulls/7"):
                raise OSError("boom")
            return original(url)

        code, lines = gate.gate({**ENV, "CHANGED_FILES": "1"}, only_the_pull, NOSLEEP.append)
    else:
        code, lines = run(world=world)
    assert code == 1 and lines[0].startswith("::error::")


def test_a_truncated_tree_fails_closed() -> None:
    world = World()
    world.truncated = True
    code, lines = run(world=world)
    assert code == 1 and lines[0].startswith("::error::")


def test_a_count_of_zero_fails_closed() -> None:
    code, lines = gate.gate({**ENV, "CHANGED_FILES": "0"}, World([]), NOSLEEP.append)
    assert code == 1 and lines[0].startswith("::error::")


@pytest.mark.parametrize("bad", ["", "abc", "A" * 40, "a" * 39, "a" * 41, "g" * 40])
def test_an_unusable_head_commit_fails_without_a_request(bad: str) -> None:
    world = World()
    code, lines = gate.gate({**ENV, "HEAD_SHA": bad}, world, NOSLEEP.append)
    assert code == 1 and lines[0].startswith("::error::") and world.urls == []


@pytest.mark.parametrize("path", ["Tools/CI/mutation.py", ".GitHub/workflows/ci.yml", "TOOLS/ci/x"])
def test_a_ci_path_in_another_case_is_a_change(path: str) -> None:
    assert run([entry(path)])[0] == 1


def test_a_file_name_with_a_newline_cannot_start_a_workflow_command() -> None:
    code, lines = run([entry("tools/ci/a\n::notice::injected")])
    assert code == 1
    assert all("\n" not in line for line in lines)
    assert not any(line.startswith("::notice::") for line in lines)


def test_a_ci_file_on_the_last_page_of_a_long_list_is_found() -> None:
    files: list[Any] = [entry(f"docs/f{i}.md") for i in range(2998)] + [entry("tools/ci/last.py")]
    code, lines = run(files)
    assert gate.MAX_PAGES == 30 and code == 1 and any("last.py" in line for line in lines)


def test_the_script_run_on_its_own_without_a_token_fails() -> None:
    env = {k: v for k, v in os.environ.items() if k != "GH_TOKEN"}
    done = subprocess.run(
        [sys.executable, "-I", str(ROOT / "tools/ci/ci_change_gate.py")],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert done.returncode == 1 and done.stdout.startswith("::error::")


# --- the workflow: run from main, never from the pull request -----------------------------

WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/ci-change-gate.yml").read_text("utf-8"))
JOB = WORKFLOW["jobs"]["ci-change-gate"]


def squash(value: object) -> str:
    return str(value).replace(" ", "")


def test_the_workflow_runs_from_main_on_pull_requests_into_main_only() -> None:
    on = WORKFLOW[True] if True in WORKFLOW else WORKFLOW["on"]  # YAML reads a bare `on` as True
    assert on == {
        "pull_request_target": {
            "branches": ["main"],
            "types": ["opened", "synchronize", "reopened", "edited"],
        }
    }  # no paths or paths-ignore filter, no other event


def test_the_workflow_has_read_only_permissions_and_one_job() -> None:
    assert WORKFLOW["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert list(WORKFLOW["jobs"]) == ["ci-change-gate"]
    assert set(WORKFLOW) <= {"name", True, "on", "permissions", "jobs"}  # nothing else, no env


def test_the_job_cannot_be_skipped_or_made_to_pass() -> None:
    assert set(JOB) == {
        "name",
        "runs-on",
        "timeout-minutes",
        "steps",
    }  # no if, no continue-on-error
    for step in JOB["steps"]:
        assert set(step) <= {"name", "uses", "with", "env", "run"}  # no if, no continue-on-error
    assert JOB["name"] == "ci-change-gate"  # the check name the ruleset requires


def test_the_workflow_checks_out_main_and_never_the_pull_request() -> None:
    checkouts = [s for s in JOB["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1 and len(JOB["steps"]) == 2
    assert squash(checkouts[0]["with"]["ref"]) == "${{github.sha}}"  # the base branch's commit
    assert checkouts[0]["with"]["persist-credentials"] is False
    assert len(checkouts[0]["uses"].split("@")[1].split()[0]) == 40  # pinned to a commit


def test_event_values_reach_the_script_only_through_env() -> None:
    for step in JOB["steps"]:
        assert "${{" not in str(step.get("run", ""))
    last = JOB["steps"][-1]
    assert last["run"].split() == ["python3", "-I", "tools/ci/ci_change_gate.py"]
    assert {k: squash(v) for k, v in last["env"].items()} == {
        "API_URL": "${{github.api_url}}",
        "REPO": "${{github.repository}}",
        "PR_NUMBER": "${{github.event.pull_request.number}}",
        "CHANGED_FILES": "${{github.event.pull_request.changed_files}}",
        "HEAD_SHA": "${{github.event.pull_request.head.sha}}",
        "GH_TOKEN": "${{github.token}}",
    }
    assert set(last["env"]) == set(ENV) | {"GH_TOKEN"}
