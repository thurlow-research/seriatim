"""Tests for tools/ci/pester_td.py and the Pester report's path into td-test-ids (#686)."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "ci" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


pester_td = load("pester_td")
td_test_ids = load("td_test_ids")


def report(*cases: tuple[str, str | None]) -> str:
    """A report shaped as Pester 5.7.1's JUnit writer shapes it: (path, outcome element)."""
    body = ""
    for name, outcome in cases:
        status = {None: "Passed", "failure": "Failed", "skipped": "Skipped"}[outcome]
        child = f'<{outcome} message="m">trace</{outcome}>' if outcome else ""
        attributes = f'name="{name}" status="{status}" classname="C.Tests.ps1"'
        body += f"<testcase {attributes}>{child}</testcase>"
    return (
        '<?xml version="1.0" encoding="utf-8"?><testsuites name="Pester">'
        f'<testsuite name="C.Tests.ps1"><properties/>{body}</testsuite></testsuites>'
    )


def annotated(tmp_path: Path, text: str) -> Path:
    source, target = tmp_path / "pester.xml", tmp_path / "junit-pester.xml"
    source.write_text(text, encoding="utf-8")
    assert pester_td.main([str(source), str(target)]) == 0
    return target


def test_the_id_shape_matches_td_test_ids() -> None:
    assert pester_td.ID_RE.pattern == td_test_ids.ID_RE.pattern


@pytest.mark.parametrize(
    "name, ids",
    [
        ("check.[WC1] a good node passes", ["WC1"]),
        ("check.on a node.[WC2] [WC3]listeners", ["WC2", "WC3"]),
        ("check.[WC2][WC2] twice", ["WC2"]),
        ("check.reads a [string] value", []),
        ("check.[string] value", []),
        ("check.mentions [WC1] later", []),
        ("[WC1] a top block.does a thing", []),
        ("check.reads node.toml", []),
    ],
)
def test_ids_are_read_from_the_start_of_an_it_name(name: str, ids: list[str]) -> None:
    assert pester_td.test_ids(name) == ids


@pytest.mark.td("PT1")
def test_only_a_passing_pester_test_discharges_its_id(tmp_path: Path) -> None:
    out = annotated(
        tmp_path,
        report(
            ("d.[WC1] passes", None),
            ("d.[WC2] fails", "failure"),
            ("d.[WC3] skips", "skipped"),
            ("d.no id", None),
        ),
    )
    passed, other, count = td_test_ids.junit_results(out)
    assert set(passed) == {"WC1"}
    assert set(other) == {"WC2", "WC3"}
    assert count == 4


@pytest.mark.td("PT1")
@pytest.mark.parametrize(
    "text",
    [None, "", "<testsuites><testsuite>", "<html/>", "<testsuites/>"],
    ids=["missing", "empty", "truncated", "wrong root", "no cases"],
)
def test_a_bad_pester_report_fails_and_writes_nothing(tmp_path: Path, text: str | None) -> None:
    source, target = tmp_path / "pester.xml", tmp_path / "junit-pester.xml"
    if text is not None:
        source.write_text(text, encoding="utf-8")
    assert pester_td.main([str(source), str(target)]) == 1
    assert not target.exists()


@pytest.mark.td("PT1")
@pytest.mark.parametrize(
    "text",
    [None, "", "<testsuites><testsuite>", "<testsuites/>"],
    ids=["missing", "empty", "truncated", "no cases"],
)
def test_a_bad_pester_report_fails_td_test_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    text: str | None,
) -> None:
    good = tmp_path / "junit.xml"
    good.write_text('<testsuites><testsuite><testcase name="t"/></testsuite></testsuites>')
    pester = tmp_path / "junit-pester.xml"
    if text is not None:
        pester.write_text(text, encoding="utf-8")
    monkeypatch.delenv("NEEDS", raising=False)
    monkeypatch.setenv("EVENT", "push")
    monkeypatch.chdir(ROOT)
    assert td_test_ids.main(["--junit", str(good), "--junit", str(pester)]) == 1
    assert "junit-pester.xml" in capsys.readouterr().out


def test_a_wrong_argument_count_is_refused() -> None:
    assert pester_td.main(["one"]) == 2


def jobs() -> dict[str, Any]:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    found: dict[str, Any] = yaml.safe_load(text)["jobs"]
    return found


def test_the_windows_leg_uploads_the_report_td_test_ids_reads() -> None:
    steps = jobs()["test"]["steps"]
    upload = [s for s in steps if s.get("with", {}).get("name") == "junit-pester"]
    assert len(upload) == 1
    # Also when a test failed, only on Windows, and an upload that fails is not ignored.
    assert "!cancelled()" in upload[0]["if"]
    assert "'Windows'" in upload[0]["if"]
    assert "continue-on-error" not in upload[0]
    assert upload[0]["with"]["if-no-files-found"] == "error"
    reader = jobs()["td-test-ids"]["steps"]
    assert [s for s in reader if s.get("with", {}).get("name") == "junit-pester"]


def test_pester_runs_on_windows_powershell_from_a_pinned_package() -> None:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    assert re.fullmatch(r"[0-9a-f]{64}", workflow["env"]["PESTER_SHA256"])
    steps = workflow["jobs"]["test"]["steps"]
    (run,) = [s for s in steps if "Invoke-Pester" in s.get("run", "")]
    # Windows PowerShell, not pwsh, and a failure throws.
    assert run["shell"] == "powershell"
    assert "Run.Throw=$true" in run["run"].replace(" ", "")
    assert "continue-on-error" not in run
    (install,) = [s for s in steps if "Expand-Archive" in s.get("run", "")]
    # The hash is compared before the package is unpacked.
    script = install["run"]
    assert script.index("$env:PESTER_SHA256") < script.index("Expand-Archive")
    assert "Get-FileHash" in script[: script.index("Expand-Archive")]


def test_no_pester_block_name_starts_with_an_id() -> None:
    """A block's bracket would be read as each of its tests' IDs (pester_td.py)."""
    files = sorted((ROOT / "tests" / "deploy" / "windows").glob("*.Tests.ps1"))
    assert files
    block = re.compile(r"""^\s*(?:Describe|Context)\s+['"]\[""", re.M | re.I)
    assert [f.name for f in files if block.search(f.read_text(encoding="utf-8"))] == []
