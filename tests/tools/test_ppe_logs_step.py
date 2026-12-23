"""The `ppe` job's container state collection, run with a stubbed Docker (#480)."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
STEPS = JOBS["ppe"]["steps"]
STEP = next(s for s in STEPS if s.get("name") == "Keep the container state")

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="the step is a Linux bash step"
)

# Functions stand in for the commands, so no daemon or coreutils `timeout` is needed. FAIL names
# the query that times out silently (exit 124); `stall` makes every query use up its whole limit,
# and `stall-after-listing` every query that is not Compose's. STOPPED names a stopped container.
STUB = r"""
timeout() {
  # TERM, then KILL for a client that ignores it; no query may have more than 10 s.
  [ "$1 $2" = "-k 5" ] && [ "$3" -ge 1 ] && [ "$3" -le 10 ] || return 99
  if [ "$FAIL" = stall ] || { [ "$FAIL" = stall-after-listing ] && [ "$5" != compose ]; }; then
    echo "$3" >> "$RUNNER_TEMP/limits"
    SECONDS=$((SECONDS + $3))  # bash's clock, which the step's budget reads
    return 124
  fi
  shift 3
  "$@"
}
docker() {
  local query="$*"
  case "$query" in
    *"ps -a -q") query=ids ;;
    *"ps -a") query=containers ;;
    inspect*) query=inspect ;;
    top*) query=top ;;
    events*) query=events ;;
  esac
  [ "$query" != "$FAIL" ] || return 124
  case "$query" in
    events) echo "events: $*" ;;
    ids) printf '%s' "$IDS" ;;
    inspect) echo "${!#} shown as $3" ;;
    top)
      [ "$2" != "$STOPPED" ] || { echo "container is not running"; return 1; }
      echo "rows of $2" ;;
  esac
}
"""


def run(
    tmp_path: Path,
    *,
    fail: str = "",
    stopped: str = "",
    ids: str = "a\nb\n",
    stub: str = STUB,
    path: str = os.environ.get("PATH", ""),
) -> dict[str, str]:
    env = os.environ | {"RUNNER_TEMP": str(tmp_path), "FAIL": fail, "STOPPED": stopped, "IDS": ids}
    env["PATH"] = path
    # GitHub runs a Linux `run:` step with no `shell:` as `bash -e {0}`.
    subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", stub + STEP["run"]],  # noqa: S607
        env=env,
        check=True,
        timeout=60,
    )
    return {p.name: p.read_text() for p in (tmp_path / "ppe-state").iterdir()}


def test_no_containers_leaves_no_failure_note(tmp_path: Path) -> None:
    files = run(tmp_path, ids="")
    assert files["containers.txt"] == files["state.txt"] == files["processes.txt"] == ""
    assert "collection failed" not in files["events.txt"]  # quality-ok: the note is the output #480


def test_a_silent_listing_timeout_is_named(tmp_path: Path) -> None:
    files = run(tmp_path, fail="ids")
    for name in ("state.txt", "processes.txt"):
        assert (
            files[name]  # quality-ok: the note is the output #480
            == "collection failed (exit 124): "
            "docker compose -p seriatim-ppe -f ppe/compose.yaml ps -a -q\n"
        )


@pytest.mark.parametrize(
    ("query", "name"),
    [
        ("containers", "containers.txt"),
        ("inspect", "state.txt"),
        ("top", "processes.txt"),
        ("events", "events.txt"),
    ],
)
def test_a_silent_query_timeout_is_named(tmp_path: Path, query: str, name: str) -> None:
    files = run(tmp_path, fail=query)
    assert (
        "collection failed (exit 124): docker "  # quality-ok: the note is the output #480
        in files[name]
    )


def test_a_silent_events_timeout_leaves_only_the_note(tmp_path: Path) -> None:
    lines = run(tmp_path, fail="events")["events.txt"].splitlines()
    assert len(lines) == 1
    assert lines[0].startswith(
        "collection failed (exit 124): docker events "  # quality-ok: the note is the output #480
    )


def test_many_stalls_share_one_budget(tmp_path: Path) -> None:
    files = run(tmp_path, fail="stall", ids="")
    listing_spent = sum(int(n) for n in (tmp_path / "limits").read_text().split())
    assert listing_spent == 30  # containers, events and the listing, 10 s each
    assert "collection failed (exit 124)" in files["state.txt"]  # quality-ok: the note #480


def test_stalled_containers_stop_at_the_budget(tmp_path: Path) -> None:
    files = run(tmp_path, fail="stall-after-listing", ids="a\nb\nc\nd\n")
    spent = sum(int(n) for n in (tmp_path / "limits").read_text().split())
    assert spent <= 60  # the step's budget, which leaves "Stop the PPE" its time
    assert (
        "collection skipped (time budget spent): docker top d"  # quality-ok: the note #480
        in files["processes.txt"]
    )


# `docker` leaves a child that ignores TERM and keeps its stdout, as a stuck Compose plugin would.
STUCK_DOCKER = """#!/bin/bash
case "$*" in
  *"ps -a -q") (trap '' TERM; exec sleep 20) & echo $! > "$RUNNER_TEMP/child"; wait ;;
esac
"""
# The real `timeout`, with the step's deadlines scaled down.
SHORT_TIMEOUT = 'timeout() { shift 3; command timeout -k 0.5 0.5 "$@"; }\n'


@pytest.mark.skipif(not shutil.which("timeout"), reason="needs a real `timeout` binary")
def test_a_stuck_compose_child_does_not_hold_the_step(tmp_path: Path) -> None:
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(STUCK_DOCKER)
    fake.chmod(0o755)
    path = f"{fake.parent}{os.pathsep}{os.environ['PATH']}"
    started = time.monotonic()
    try:
        files = run(tmp_path, stub=SHORT_TIMEOUT, path=path)
        elapsed = time.monotonic() - started
    finally:
        if (tmp_path / "child").exists():
            with contextlib.suppress(ProcessLookupError, ValueError):  # gone, or not yet written
                os.kill(int((tmp_path / "child").read_text()), signal.SIGKILL)
    assert elapsed < 10  # the child sleeps 20 s
    assert "collection failed (exit 124)" in files["state.txt"]  # quality-ok: the note #480


def test_a_stopped_container_keeps_the_others_rows(tmp_path: Path) -> None:
    rows = run(tmp_path, stopped="a")["processes.txt"]
    assert (
        "== a\ncontainer is not running\ncollection"  # quality-ok: the note is the output #480
        in rows
    )
    assert "== b\nrows of b\n" in rows  # quality-ok: the note is the output #480


def test_the_events_end_has_subseconds(tmp_path: Path) -> None:
    words = run(tmp_path)["events.txt"].split()
    until = words[words.index("--until") + 1]
    if sys.platform == "linux":  # BSD `date` has no %N; the job runs on Ubuntu
        assert until.partition(".")[2].isdigit()


def test_inspect_keeps_the_state_and_never_the_environment(tmp_path: Path) -> None:
    lines = run(tmp_path, ids="a\n")["state.txt"]
    assert (
        lines == "a shown as {{.Name}} {{.Id}} {{json .State}}\n"  # quality-ok: the format #480
    )


def test_the_logs_and_the_report_upload_before_the_state_queries() -> None:
    # A cancelled job has one cutoff for all its last steps: whatever runs first gets the time.
    names = [s.get("with", {}).get("name") or s.get("name") for s in STEPS]
    order = [
        "Keep the full container logs",
        "ppe-logs",
        "junit-ppe",
        "Keep the container state",
        "ppe-state",
        "Stop the PPE",
    ]
    assert [n for n in names if n in order] == order
    logs = next(s for s in STEPS if s.get("name") == "Keep the full container logs")
    assert "ppe-state" not in logs["run"]
    for query in ("docker inspect", "docker top", "docker events"):
        assert query not in logs["run"]
    upload = next(s for s in STEPS if s.get("with", {}).get("name") == "ppe-state")
    assert (
        STEP["if"] == upload["if"] == "failure() || cancelled()"  # quality-ok: the condition #480
    )
    assert (
        upload["with"]["path"] == "${{ runner.temp }}/ppe-state"  # quality-ok: the step's dir #480
    )
