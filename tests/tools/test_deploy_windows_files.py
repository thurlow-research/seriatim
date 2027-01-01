"""The Windows installer's data files (TD-slice-5 §3, §4)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WINDOWS = ROOT / "deploy" / "windows"


def requirement_lines(text: str) -> list[str]:
    """The pins, markers and hashes, without uv's comments."""
    return [s for line in text.splitlines() if (s := line.strip()) and not s.startswith("#")]


@pytest.mark.td("WI9")
def test_requirements_match_the_lock() -> None:
    uv = shutil.which("uv")
    assert uv is not None, "uv is needed to export uv.lock"
    exported = subprocess.run(
        [uv, "export", "--frozen", "--package", "seriatim-node", "--no-dev",
         "--no-emit-workspace", "--no-header", "--format", "requirements-txt"],
        cwd=ROOT, capture_output=True, encoding="utf-8", check=True,
    ).stdout  # fmt: skip
    committed = (WINDOWS / "requirements.txt").read_text(encoding="utf-8")
    assert requirement_lines(committed) == requirement_lines(exported)


def test_the_winsw_pin_names_a_hash_a_version_and_that_versions_url() -> None:
    (line,) = (WINDOWS / "winsw.sha256").read_text(encoding="ascii").splitlines()
    digest, version, url = line.split()
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert re.fullmatch(r"v\d+\.\d+\.\d+", version)
    assert url == f"https://github.com/winsw/winsw/releases/download/{version}/WinSW-x64.exe"
