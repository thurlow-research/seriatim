"""The `ppe` job's log collection, run with a stubbed Docker (#480)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
STEP = next(s for s in JOBS["ppe"]["steps"] if s.get("name") == "Keep the full container logs")

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="the step is a Linux bash step"
)

# Functions stand in for the commands, so no daemon or coreutils `timeout` is needed. FAIL names
# the query that times out silently (exit 124); STOPPED names a container that has stopped.
STUB = r"""
timeout() {
  [ "$1 $2 $3" = "-k 5 30" ] || return 99  # TERM, then KILL for a client that ignores it
  shift 3
  "$@"
}
docker() {
  local query="$*"
  case "$query" in
    *"ps -a --services") return 0 ;;
    *"ps -a -q") query=ids ;;
    *"ps -a") query=containers ;;
    inspect*) query=inspect ;;
    top*) query=top ;;
    events*) echo "events: $*"; query=events ;;
  esac
  [ "$query" != "$FAIL" ] || return 124
  case "$query" in
    ids) printf '%s' "$IDS" ;;
    inspect) echo "${!#} shown as $3" ;;
    top)
      [ "$2" != "$STOPPED" ] || { echo "container is not running"; return 1; }
      echo "rows of $2" ;;
  esac
}
"""


def run(
    tmp_path: Path, *, fail: str = "", stopped: str = "", ids: str = "a\nb\n"
) -> dict[str, str]:
    env = os.environ | {"RUNNER_TEMP": str(tmp_path), "FAIL": fail, "STOPPED": stopped, "IDS": ids}
    # GitHub runs a Linux `run:` step with no `shell:` as `bash -e {0}`.
    subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", STUB + STEP["run"]],  # noqa: S607
        env=env,
        check=True,
        timeout=60,
    )
    return {p.name: p.read_text() for p in (tmp_path / "ppe-logs").iterdir()}


def test_no_containers_leaves_no_failure_note(tmp_path: Path) -> None:
    files = run(tmp_path, ids="")
    assert files["containers.txt"] == files["state.txt"] == files["processes.txt"] == ""
    assert "collection failed" not in files["events.txt"]  # quality-ok: the note is the output #480


def test_a_silent_listing_timeout_is_named(tmp_path: Path) -> None:
    files = run(tmp_path, fail="ids")
    for name in ("state.txt", "processes.txt"):
        assert (
            files[name]  # quality-ok: the note is the output #480
            == "collection failed (exit 124): docker compose ps -a -q\n"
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
