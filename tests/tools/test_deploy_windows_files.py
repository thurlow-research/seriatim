"""The Windows installer's data files (TD-slice-5 §3, §4)."""

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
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


def service(name: str) -> tuple[ET.Element, dict[str, str]]:
    # The repo's own template, not outside input.
    root = ET.parse(WINDOWS / f"{name}.xml").getroot()  # nosec B314
    return root, {e.attrib["name"]: e.attrib["value"] for e in root.findall("env")}


def test_the_ollama_template_sets_every_residency_value() -> None:
    root, env = service("seriatim-ollama")
    assert root.findtext("arguments") == "serve"
    assert env == {
        "OLLAMA_HOST": "127.0.0.1:@OLLAMA_PORT@",
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_MAX_LOADED_MODELS": "@OLLAMA_MAX_LOADED_MODELS@",
        "OLLAMA_KEEP_ALIVE": "@OLLAMA_KEEP_ALIVE@",
        "OLLAMA_MAX_QUEUE": "@OLLAMA_MAX_QUEUE@",
        "OLLAMA_MODELS": "@OLLAMA_MODELS@",
    }


def test_the_node_template_runs_the_module_after_ollama() -> None:
    root, env = service("seriatim-node")
    assert root.findtext("arguments") == "-m seriatim_node"
    assert root.findtext("depend") == "seriatim-ollama"
    assert env == {"SERIATIM_NODE_CONFIG": "@NODE_CONFIG@"}


@pytest.mark.parametrize("name", ["seriatim-ollama", "seriatim-node"])
def test_a_registered_service_is_manual_restarts_and_rolls_its_log(name: str) -> None:
    root, _ = service(name)
    assert root.findtext("id") == name
    assert root.findtext("startmode") == "Manual"
    failure = root.find("onfailure")
    assert failure is not None and failure.attrib["action"] == "restart"
    log = root.find("log")
    assert log is not None and log.attrib["mode"] == "roll-by-size"
