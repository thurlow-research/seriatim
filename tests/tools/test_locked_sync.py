"""CI fails on a uv.lock that no longer matches the manifests (#252; SPEC REQ-63, ADR-001 T14).

`uv sync --frozen` installs whatever the lock says without checking it against the
pyproject manifests, so a PR that changed a pin and left uv.lock alone was tested and
audited on the old dependency set. The workflows sync with `--locked`, which refuses a
stale lock, and the release checks the lock before it builds.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
TIMEOUT_S = 120

_MEMBER = (
    '[project]\nname = "b"\nversion = "0.1.0"\nrequires-python = ">=3.10"\ndependencies = []\n'
)
_ROOT_TOML = (
    '[project]\nname = "a"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n'
    "dependencies = [{deps}]\n\n"
    "[tool.uv.sources]\nb = {{ workspace = true }}\n\n"
    '[tool.uv.workspace]\nmembers = ["b"]\n'
)


def _uv(ws: Path, *args: str) -> subprocess.CompletedProcess[str]:
    uv = shutil.which("uv")
    assert uv is not None, "the job's uv is not on PATH"
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_")}
    env["UV_CACHE_DIR"] = str(ws.parent / "uv-cache")
    return subprocess.run(
        [uv, *args, "--offline", "--no-config", "--python", sys.executable],
        cwd=ws,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
    )


@pytest.fixture
def stale(tmp_path: Path) -> Path:
    """A workspace locked, then given a new dependency pin with uv.lock left as it was."""
    ws = tmp_path / "ws"
    (ws / "b").mkdir(parents=True)
    (ws / "b" / "pyproject.toml").write_text(_MEMBER)
    (ws / "pyproject.toml").write_text(_ROOT_TOML.format(deps=""))
    done = _uv(ws, "lock")
    assert done.returncode == 0, done.stderr
    lock = (ws / "uv.lock").read_bytes()
    (ws / "pyproject.toml").write_text(_ROOT_TOML.format(deps='"b==0.1.0"'))
    assert (ws / "uv.lock").read_bytes() == lock
    return ws


def test_frozen_sync_accepts_a_stale_lock(stale: Path) -> None:
    """The finding: --frozen goes ahead on the old lock and exits 0."""
    done = _uv(stale, "sync", "--frozen", "--no-install-workspace")
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "args", [("sync", "--locked", "--no-install-workspace"), ("lock", "--check")]
)
def test_locked_sync_and_lock_check_refuse_a_stale_lock(stale: Path, args: tuple[str, ...]) -> None:
    lock = (stale / "uv.lock").read_bytes()
    done = _uv(stale, *args)
    assert done.returncode != 0
    assert "needs to be updated" in done.stderr
    assert (stale / "uv.lock").read_bytes() == lock  # the check never rewrites the lock


def test_locked_sync_accepts_a_current_lock(stale: Path) -> None:
    assert _uv(stale, "lock").returncode == 0
    done = _uv(stale, "sync", "--locked", "--no-install-workspace")
    assert done.returncode == 0, done.stderr


# --- The workflows: every job checks the lock before it uses it -------------------------

_SUBCOMMANDS = {"sync", "run", "export", "lock", "pip", "build", "tool", "venv", "tree"}
_SEPARATORS = re.compile(r"&&|\|\||[;|\n]")
# A shell comment starts at a `#` that begins a word; `a#b` and `${#x}` are not comments.
# Quoted strings are not tracked (the scan's stated limit, SPEC REQ-63).
_COMMENT = re.compile(r"(^|\s)#.*$")
# Step conditions that run a step even after an earlier step failed.
_AFTER_FAILURE = re.compile(r"\b(always|failure|cancelled)\s*\(", re.IGNORECASE)


def _code(script: str) -> str:
    """The script with comments dropped and backslash continuations joined."""
    lines = [_COMMENT.sub("", line).rstrip() for line in script.splitlines()]
    return "\n".join(lines).replace("\\\n", " ")


def uv_commands(script: str) -> list[list[str]]:
    """Each `uv` command in a step's script, as its words from the subcommand on.

    Comments are dropped, backslash continuations joined, and global options before the
    subcommand (`uv --project x sync`) skipped. Only `uv` invoked by that bare name is seen.
    """
    found = []
    for segment in _SEPARATORS.split(_code(script)):
        words = segment.split()
        for i, word in enumerate(words):
            if word != "uv":
                continue
            sub = next((j for j in range(i + 1, len(words)) if words[j] in _SUBCOMMANDS), None)
            if sub is not None:
                found.append(words[sub:])
    return found


def _is_check(cmd: list[str]) -> bool:
    sub, opts = cmd[0], cmd[1:]
    return "--locked" in opts or (sub == "lock" and "--check" in opts)


def _fails_on_check(step: dict) -> bool:
    """A failed check in this step stops the rest of it and fails it.

    `|| true` or a pipe (`uv sync --locked | tee log`; the default bash has no pipefail)
    can hide the check's exit status, as can `continue-on-error`.
    """
    return "|" not in _code(str(step.get("run") or "")) and not step.get("continue-on-error")


def _always_reached(step: dict) -> bool:
    """A step that runs whenever the job gets to it and whose failed check fails the job.

    A step with any `if:` may be skipped, so it completes no lock check for the steps after it.
    """
    return "if" not in step and _fails_on_check(step)


def lock_problems(workflow: dict, name: str) -> list[str]:
    """Each place a job uses uv.lock without a completed check before it, or skips the check.

    A check completes for later steps only in a step that always runs and fails the job
    (`_always_reached`), in a job without `continue-on-error`. Within one step, a check that
    fails the step (`_fails_on_check`) covers the commands after it. A step that runs even
    after a failure (`always()`, `failure()`, `cancelled()`) must check the lock itself.
    """
    bad = []
    if "UV_FROZEN" in (workflow.get("env") or {}):
        bad.append(f"{name}: workflow env sets UV_FROZEN")
    for job_id, job in (workflow.get("jobs") or {}).items():
        if "UV_FROZEN" in (job.get("env") or {}):
            bad.append(f"{name}:{job_id}: job env sets UV_FROZEN")
        steps = job.get("steps") or []
        if job.get("continue-on-error") and any(
            uv_commands(str(s.get("run") or "")) for s in steps
        ):
            bad.append(f"{name}:{job_id}: a job that uses uv sets continue-on-error")
        checked = False
        for n, step in enumerate(steps, 1):
            if "UV_FROZEN" in (step.get("env") or {}):
                bad.append(f"{name}:{job_id} step {n}: env sets UV_FROZEN")
            after_failure = bool(_AFTER_FAILURE.search(str(step.get("if") or "")))
            here = False  # a check earlier in this step that fails it
            for cmd in uv_commands(str(step.get("run") or "")):
                sub, opts = cmd[0], cmd[1:]
                where = f"{name}:{job_id} step {n}: uv {' '.join(cmd)}"
                if sub == "sync" and ("--locked" not in opts or "--frozen" in opts):
                    bad.append(f"{where}: a sync without --locked")
                elif _is_check(cmd):
                    if not _fails_on_check(step):
                        bad.append(f"{where}: a lock check whose failure can be ignored")
                    here = here or _fails_on_check(step)
                    checked = checked or _always_reached(step)
                elif (sub in {"run", "export"} or "--frozen" in opts) and not here:
                    if not checked:
                        bad.append(f"{where}: uses uv.lock before the job checks it")
                    elif after_failure:
                        bad.append(f"{where}: uses uv.lock even after the lock check failed")
    return bad


def _workflows() -> list[Path]:
    return sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])


def test_every_workflow_job_checks_the_lock_before_it_uses_it() -> None:
    bad = []
    syncs = 0
    for path in _workflows():
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        bad += lock_problems(workflow, path.name)
        for job in (workflow.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                syncs += sum(c[0] == "sync" for c in uv_commands(str(step.get("run") or "")))
    assert syncs >= 10, (
        f"only {syncs} `uv sync` steps found: the scan is looking in the wrong place"
    )
    assert bad == []


def _steps(*steps: dict) -> dict:
    return {"jobs": {"j": {"steps": list(steps)}}}


def _job(*runs: str, env: dict[str, str] | None = None) -> dict:
    job: dict = {"steps": [{"run": r} for r in runs]}
    if env:
        job["env"] = env
    return {"jobs": {"j": job}}


@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        (_job("uv sync --frozen", "uv run --frozen pytest"), "a sync without --locked"),
        (_job("uv sync"), "a sync without --locked"),
        (_job("uv run --frozen pytest"), "before the job checks it"),
        (_job("uv export --no-emit-workspace > r.txt"), "before the job checks it"),
        (_job("uv --project node sync --frozen"), "a sync without --locked"),
        (_job("echo hi && uv sync --frozen"), "a sync without --locked"),
        (_job("uv sync \\\n  --frozen"), "a sync without --locked"),
        (_job("uv run --frozen x", "uv sync --locked"), "before the job checks it"),
        (_job("uv sync --locked", env={"UV_FROZEN": "1"}), "UV_FROZEN"),
        ({"env": {"UV_FROZEN": "1"}, "jobs": {}}, "UV_FROZEN"),
        (
            {"jobs": {"j": {"steps": [{"run": "uv sync --locked", "env": {"UV_FROZEN": "1"}}]}}},
            "UV_FROZEN",
        ),
        (_job('echo "x" #note', "uv sync --frozen"), "a sync without --locked"),
        (_job("echo a#b; uv sync --frozen"), "a sync without --locked"),
        (
            _steps(
                {"run": "uv sync --locked", "if": "github.event_name == 'push'"},
                {"run": "uv run --frozen pytest"},
            ),
            "before the job checks it",
        ),
        (
            _steps({"run": "uv lock --check", "if": "success()"}, {"run": "uv export --frozen"}),
            "before the job checks it",
        ),
        (
            _steps(
                {"run": "uv sync --locked", "continue-on-error": True},
                {"run": "uv run --frozen pytest"},
            ),
            "whose failure can be ignored",
        ),
        (
            _job("uv sync --locked || true", "uv run --frozen pytest"),
            "whose failure can be ignored",
        ),
        (
            _job("uv sync --locked | tee sync.log", "uv run --frozen pytest"),
            "whose failure can be ignored",
        ),
        (
            _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "Always()"}),
            "after the lock check failed",
        ),
        (
            _steps(
                {"run": "uv sync --locked"}, {"run": "uv run --frozen report", "if": "always()"}
            ),
            "after the lock check failed",
        ),
        (
            _steps(
                {"run": "uv sync --locked"},
                {"run": "uv run --frozen x", "if": "${{ failure() || cancelled() }}"},
            ),
            "after the lock check failed",
        ),
        (
            _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "!cancelled()"}),
            "after the lock check failed",
        ),
        (
            {"jobs": {"j": {"continue-on-error": True, "steps": [{"run": "uv sync --locked"}]}}},
            "sets continue-on-error",
        ),
    ],
)
def test_the_scan_finds_an_unchecked_lock(workflow: dict, why: str) -> None:
    bad = lock_problems(workflow, "w.yml")
    assert bad, "the scan missed it"
    assert why in bad[0]


@pytest.mark.parametrize(
    "workflow",
    [
        _job(
            "uv sync --locked  # comment --frozen", "uv run --frozen pytest", "uv export --frozen"
        ),
        _job("uv lock --check --offline", "uv build --package seriatim-node"),
        _job("uv run --locked pytest"),
        _job("echo uv --frozen", "python3 -I x.py"),
        {"jobs": {"j": {"uses": "./other.yml"}}},
        _steps({"run": "uv sync --locked"}, {"run": "uv run --frozen x", "if": "matrix.a == 1"}),
        _steps({"run": "uv sync --locked"}, {"run": "uv run --locked x", "if": "always()"}),
        _steps({"run": "uv sync --locked"}, {"run": "docker ps", "if": "always()"}),
        _steps(
            {"run": "uv sync --locked", "if": "runner.os == 'Linux'"}, {"run": "uv run --locked x"}
        ),
        _steps({"run": "uv sync --locked\nuv run --frozen x", "if": "always()"}),
        _steps({"run": "uv sync --locked && uv run --frozen x", "if": "matrix.os == 1"}),
        _job("uv sync --locked", "uv run --frozen pytest | tee out.log"),
    ],
)
def test_the_scan_passes_a_checked_lock(workflow: dict) -> None:
    assert lock_problems(workflow, "w.yml") == []


def release_problems(workflow: dict) -> list[str]:
    """Each build job that can build without a completed offline lock check before it."""
    bad = []
    builders = 0
    for job_id, job in (workflow.get("jobs") or {}).items():
        steps = job.get("steps") or []
        if not any(c[0] == "build" for s in steps for c in uv_commands(str(s.get("run") or ""))):
            continue
        builders += 1
        if job.get("continue-on-error"):
            bad.append(f"job {job_id} sets continue-on-error")
        checked = False
        for step in steps:
            after_failure = bool(_AFTER_FAILURE.search(str(step.get("if") or "")))
            here = False
            for cmd in uv_commands(str(step.get("run") or "")):
                if cmd[0] == "lock" and "--check" in cmd and "--offline" in cmd:
                    here = here or _fails_on_check(step)
                    checked = checked or _always_reached(step)
                elif cmd[0] == "build" and not here:
                    if checked and after_failure:
                        bad.append(f"job {job_id} builds even after the lock check failed")
                    elif not checked:
                        bad.append(
                            f"job {job_id} builds without a completed "
                            "`uv lock --check --offline` before it"
                        )
    if not builders:
        bad.append("no `uv build` step")
    return bad


def test_the_release_checks_the_lock_offline_before_it_builds() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "release.yml").read_text(encoding="utf-8"))
    assert release_problems(workflow) == []


_BUILD = {"run": "uv build --package seriatim-node"}
_CHECK = {"run": "uv lock --check --offline"}


@pytest.mark.parametrize(
    ("workflow", "why"),
    [
        (_steps(_BUILD), "without a completed"),
        (_steps(_BUILD, _CHECK), "without a completed"),
        (_steps({**_CHECK, "if": "github.ref_type == 'tag'"}, _BUILD), "without a completed"),
        (_steps({**_CHECK, "continue-on-error": True}, _BUILD), "without a completed"),
        (_steps({"run": "uv lock --check --offline || true"}, _BUILD), "without a completed"),
        (_steps({"run": "uv lock --check"}, _BUILD), "without a completed"),
        (_steps(_CHECK, {**_BUILD, "if": "always()"}), "even after the lock check failed"),
        (
            _steps(_CHECK, {**_BUILD, "if": "failure() || cancelled()"}),
            "even after the lock check failed",
        ),
        (_steps({"run": "uv build && uv lock --check --offline"}), "without a completed"),
        (
            {"jobs": {"j": {"continue-on-error": True, "steps": [_CHECK, _BUILD]}}},
            "continue-on-error",
        ),
        (_steps(_CHECK), "no `uv build` step"),
    ],
)
def test_the_release_scan_finds_an_unchecked_build(workflow: dict, why: str) -> None:
    bad = release_problems(workflow)
    assert bad, "the scan missed it"
    assert why in bad[0]


@pytest.mark.parametrize(
    "workflow",
    [
        _steps(_CHECK, {**_BUILD, "if": "success()"}),
        _steps({"run": "uv lock --check --offline && uv build", "if": "always()"}),
    ],
)
def test_the_release_scan_passes_a_checked_build(workflow: dict) -> None:
    assert release_problems(workflow) == []
