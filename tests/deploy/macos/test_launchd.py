"""The launchd templates and the pins of a macOS node (TD-slice-6 §2, §3)."""

import plistlib
import re
from pathlib import Path
from typing import Any

import pytest

MACOS = Path(__file__).resolve().parents[3] / "deploy" / "macos"
LOGS = "/Library/Application Support/seriatim/logs"


def load(name: str) -> dict[str, Any]:
    with open(MACOS / f"org.seriatim.{name}.plist", "rb") as f:
        job: dict[str, Any] = plistlib.load(f)
    return job


@pytest.mark.parametrize("name", ["ollama", "node"])
def test_each_service_runs_through_logpipe_into_its_own_log_directory(name: str) -> None:
    job = load(name)

    assert job["Label"] == f"org.seriatim.{name}"
    assert job["ProgramArguments"][:4] == [
        "@PYTHON@",
        "-I",
        "/usr/local/seriatim/scripts/logpipe.py",
        f"{LOGS}/{name}/{name}.log",
    ]


@pytest.mark.parametrize("name", ["guard", "maintenance"])
def test_each_root_job_checks_the_scripts_in_its_plist_before_reading_one(name: str) -> None:
    job = load(name)
    shell, flag, program, *arguments = job["ProgramArguments"]

    assert job["Label"] == f"org.seriatim.{name}"
    assert (shell, flag) == ("/bin/bash", "-c")
    assert arguments == [
        "seriatim-root-job",
        f"{LOGS}/{name}/{name}.log",
        f"/usr/local/seriatim/scripts/{name}.sh",
    ]
    # launchd checks who owns the plist, so the one startup step is the same text in both.
    assert program == load("guard")["ProgramArguments"][2]
    # The plist is the artifact here: only exec hands launchd's TERM to the entry.
    assert 'exec /bin/bash "$p/scripts/root-job.sh" "$@"' in program  # quality-ok: exec #755
    assert "source " not in program


def test_the_services_run_as_their_accounts_and_are_kept_alive() -> None:
    for name in ("ollama", "node"):
        job = load(name)
        assert job["UserName"] == f"_seriatim-{name}"
        assert job["KeepAlive"] is True
        assert job["ExitTimeOut"] == 60
    assert load("node")["ProgramArguments"][4:] == ["@VENV_PYTHON@", "-m", "seriatim_node"]
    assert load("ollama")["EnvironmentVariables"]["OLLAMA_NUM_PARALLEL"] == "1"


def test_the_guard_runs_every_minute_and_maintenance_on_sunday_as_root() -> None:
    guard, maintenance = load("guard"), load("maintenance")

    assert (guard["StartInterval"], guard["RunAtLoad"]) == (60, True)
    assert maintenance["StartCalendarInterval"] == {"Weekday": 0, "Hour": 3, "Minute": 0}
    assert "UserName" not in guard and "UserName" not in maintenance
    assert "RunAtLoad" not in maintenance


def test_every_pin_has_a_version_a_full_digest_and_its_own_url() -> None:
    lines = [
        line.split()
        for line in (MACOS / "pins.sha256").read_text().splitlines()
        if line and not line.startswith("#")
    ]

    assert [line[0] for line in lines] == ["python", "gh"]
    for _, version, digest, url in lines:
        assert re.fullmatch("[0-9a-f]{64}", digest)
        assert url.startswith("https://github.com/")
        assert version.split("+")[-1] in url
