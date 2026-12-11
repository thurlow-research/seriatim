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


def _commands(path: Path, verb: str) -> list[str]:
    """Each `uv <verb>` invocation in a workflow, with its line number."""
    found = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        code = line.split("#", 1)[0]
        if re.search(rf"\buv {verb}\b", code):
            found.append(f"{path.name}:{n}: {code.strip()}")
    return found


def test_every_workflow_sync_is_locked() -> None:
    syncs = [c for p in sorted(WORKFLOWS.glob("*.yml")) for c in _commands(p, "sync")]
    assert syncs, "no `uv sync` found: the scan is looking in the wrong place"
    bad = [c for c in syncs if "--locked" not in c or "--frozen" in c]
    assert bad == [], f"`uv sync` without --locked: {bad}"


def test_the_release_checks_the_lock_before_it_builds() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    check = text.find("uv lock --check")
    build = text.find("uv build")
    assert check != -1, "release.yml never checks uv.lock"
    assert build != -1
    assert check < build, "release.yml checks uv.lock only after it builds"
