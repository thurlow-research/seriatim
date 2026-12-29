"""The thresholds in ci/gates.toml and the check that guards them (SPEC §7.9)."""

import importlib.util
import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

ROOT = Path(__file__).parents[2]
HEAD = "a" * 40
ENVIRON = {
    "GITHUB_REPOSITORY": "o/r",
    "ENGSYS_HEAD_SHA": HEAD,
    "ENGSYS_PULL_NUMBER": "7",
    "ENGSYS_THRESHOLD_APPROVERS": "Maintainer",
}


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / f"tools/ci/{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


thresholds = load("thresholds")
mutation = load("mutation")


def gates(path: Path, coverage: int = 80, mutation_score: int = 75) -> Path:
    path.write_text(f"[thresholds]\ncoverage = {coverage}\nmutation = {mutation_score}\n")
    return path


def review(state: str, login: str = "maintainer", commit: str = HEAD) -> dict[str, object]:
    return {"user": {"login": login}, "state": state, "commit_id": commit}


def run(tmp_path: Path, coverage: int, reviews: list[dict[str, object]]) -> int:
    """main has raised coverage to 90 since the pull request branched from 80."""
    trusted = gates(tmp_path / "trusted.toml", coverage=90)
    subject = gates(tmp_path / "subject.toml", coverage=coverage)
    base = gates(tmp_path / "base.toml")
    result: int = thresholds.check(trusted, subject, ENVIRON, lambda *_: reviews, base=base)
    return result


# 80 is unchanged from the merge base, so it is not this pull request's lowering.
@pytest.mark.parametrize("coverage", [80, 90, 95])
def test_a_kept_or_raised_threshold_needs_no_approval(tmp_path: Path, coverage: int) -> None:
    assert run(tmp_path, coverage, []) == 0


@pytest.mark.parametrize(
    ("reviews", "result"),
    [
        ([], 1),
        ([review("APPROVED")], 0),
        ([review("APPROVED", commit="b" * 40)], 1),
        ([review("APPROVED", login="someone")], 1),
        ([review("APPROVED"), review("DISMISSED")], 1),
    ],
)
def test_a_lowered_threshold_needs_the_maintainers_approval_of_the_head(
    tmp_path: Path, reviews: list[dict[str, object]], result: int
) -> None:
    # A raise over the merge base that is still below main's value.
    assert run(tmp_path, 85, reviews) == result


def test_a_review_with_no_author_is_skipped(tmp_path: Path) -> None:
    gone: dict[str, object] = {"user": None, "state": "APPROVED", "commit_id": HEAD}
    assert run(tmp_path, 85, [gone]) == 1
    assert run(tmp_path, 85, [gone, review("APPROVED")]) == 0


@pytest.mark.parametrize("entry", ["x", {}, {"user": "maintainer"}])
def test_a_malformed_review_is_still_refused(tmp_path: Path, entry: object) -> None:
    with pytest.raises(
        thresholds.ThresholdError,
        match="unexpected review",  # quality-ok: the refusal #544
    ):
        run(tmp_path, 85, [cast("dict[str, object]", entry)])


def test_an_invalid_values_key_is_not_echoed(tmp_path: Path) -> None:
    path = tmp_path / "gates.toml"
    path.write_text('[thresholds]\n"x\\n::stop-commands::y" = 0\n')
    with pytest.raises(thresholds.ThresholdError) as caught:
        thresholds.thresholds(path)
    assert "::" not in str(caught.value)


def test_every_reader_refuses_bare_carriage_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "gates.toml"
    path.write_bytes(b"[thresholds]\rcoverage = 80\rmutation = 75\r")
    with pytest.raises(
        thresholds.ThresholdError,
        match="not valid TOML",  # quality-ok: the refusal #544
    ):
        thresholds.thresholds(path)
    monkeypatch.setattr(mutation, "GATES", path)
    with pytest.raises(
        mutation.GateError,
        match="no readable",  # quality-ok: the refusal #544
    ):
        mutation.minimum_score()


def test_a_removed_file_counts_as_lowered(tmp_path: Path) -> None:
    trusted = gates(tmp_path / "trusted.toml")
    found = thresholds.check(
        trusted, tmp_path / "absent.toml", ENVIRON, lambda *_: [], base=trusted
    )
    assert found == 1


@pytest.mark.skipif(os.name == "nt", reason="the checker runs on Linux")
def test_the_extracted_copy_is_the_commits_own(tmp_path: Path) -> None:
    git = [
        "git",
        "-C",
        str(tmp_path),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "init", "-q"], check=True)
    (tmp_path / "ci").mkdir()
    gates(tmp_path / "ci/gates.toml", coverage=81)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "gates"], check=True)
    commit = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    gates(tmp_path / "ci/gates.toml", coverage=1)  # the worktree is not what is read
    output = tmp_path / "out.toml"
    assert thresholds.extract_base(tmp_path / ".git", commit, output)
    assert thresholds.thresholds(output) == {"coverage": 81, "mutation": 75}


def test_the_repositorys_own_file_is_valid_for_both_readers() -> None:
    found = thresholds.thresholds(ROOT / "ci/gates.toml")
    assert found is not None and set(found) == {"coverage", "mutation"}
    assert mutation.minimum_score() == found["mutation"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[thresholds]\nmutation = 0\n",
        "[thresholds]\n",
        f"[thresholds]\nmutation = {'9' * 5000}\n",
    ],
    ids=["empty", "zero", "no-key", "too-long"],
)
def test_the_mutation_gate_refuses_an_unusable_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    path = tmp_path / "gates.toml"
    path.write_text(text)
    monkeypatch.setattr(mutation, "GATES", path)
    with pytest.raises(mutation.GateError):
        mutation.minimum_score()


@pytest.fixture
def redirecting_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[list[str], list[int]]]:
    """A local API that redirects its first path and records every path asked for."""
    asked: list[str] = []
    codes = [302]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            self.send_response(codes[0] if len(asked) == 1 else 200)
            if len(asked) == 1:
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, format: str, *args: object) -> None:
            pass

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(thresholds, "API", f"http://127.0.0.1:{server.server_address[1]}")
    yield asked, codes
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirected_review_request_is_refused(
    redirecting_api: tuple[list[str], list[int]], code: int
) -> None:
    asked, codes = redirecting_api
    codes[0] = code
    with pytest.raises(
        thresholds.ThresholdError,
        match="redirects are refused",  # quality-ok: the refusal, not the failure #249
    ) as caught:
        thresholds.github("token")("/reviews", "page=1")
    assert str(code) in str(caught.value)
    assert asked == ["/reviews?page=1"]
