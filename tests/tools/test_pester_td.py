"""Tests for tools/ci/pester_td.py and the Pester report's path into td-test-ids (#686)."""

from __future__ import annotations

import importlib.util
import json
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


def report(*cases: tuple[str, str]) -> str:
    """Results shaped as run_pester.ps1 writes them: (`It` name, result), with its BOM."""
    return "\ufeff" + json.dumps(
        [{"name": n, "path": f"d.{n}", "file": "C.Tests.ps1", "result": r} for n, r in cases]
    )


def converted(tmp_path: Path, text: str, *extra: str) -> tuple[int, Path]:
    source, target = tmp_path / "pester.json", tmp_path / "junit-pester.xml"
    source.write_text(text, encoding="utf-8")
    return pester_td.main([str(source), str(target), *extra]), target


def test_the_id_shape_matches_td_test_ids() -> None:
    assert pester_td.ID_RE.pattern == td_test_ids.ID_RE.pattern


@pytest.mark.parametrize(
    "name, ids",
    [
        ("[WC1] a good node passes", ["WC1"]),
        ("[WC2] [WC3]listeners", ["WC2", "WC3"]),
        ("[WC2][WC2] twice", ["WC2"]),
        ("[string] value", []),
        ("[string] [WC1] appears literally in the log", []),
        ("[WC1] [string] [WC2] value", ["WC1"]),
        ("reads a [string] value", []),
        ("mentions [WC1] later", []),
        ("mentions a dot.[WC1] later", []),
        ("", []),
    ],
)
def test_ids_are_read_from_the_start_of_an_it_name(name: str, ids: list[str]) -> None:
    assert pester_td.test_ids(name) == ids


def test_a_block_name_in_the_path_declares_nothing(tmp_path: Path) -> None:
    case = {"name": "keeps its log", "path": "d.[WC1] network.keeps its log"}
    text = json.dumps([case | {"file": "C.Tests.ps1", "result": "Passed"}])
    code, out = converted(tmp_path, text)
    assert code == 0
    assert td_test_ids.junit_results(out) == ({}, {}, 1)


@pytest.mark.td("PT1")
def test_only_a_passing_pester_test_discharges_its_id(tmp_path: Path) -> None:
    code, out = converted(
        tmp_path,
        report(
            ("[WC1] passes", "Passed"),
            ("[WC2] fails", "Failed"),
            ("[WC3] skips", "Skipped"),
            ("[WC4] not run", "NotRun"),
            ("no id", "Passed"),
        ),
    )
    assert code == 0
    passed, other, count = td_test_ids.junit_results(out)
    assert set(passed) == {"WC1"}
    assert set(other) == {"WC2", "WC3", "WC4"}
    assert count == 5


@pytest.mark.parametrize("ids, code", [(["WC1"], 0), (["WC1", "WC2"], 1), (["WC2"], 1)])
def test_expect_requires_exactly_the_passing_ids(tmp_path: Path, ids: list[str], code: int) -> None:
    text = report(("[WC1] passes", "Passed"), ("[WC2] fails", "Failed"))
    assert converted(tmp_path, text, "--expect", *ids)[0] == code


@pytest.mark.td("PT1")
@pytest.mark.parametrize(
    "text",
    [None, "", "[{", "{}", "[]", "[1]", '[{"name": "n"}]'],
    ids=["missing", "empty", "truncated", "not a list", "no cases", "not a case", "short"],
)
def test_a_bad_pester_report_fails_and_writes_nothing(tmp_path: Path, text: str | None) -> None:
    source, target = tmp_path / "pester.json", tmp_path / "junit-pester.xml"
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
    with pytest.raises(SystemExit) as e:
        pester_td.main(["one"])
    assert e.value.code == 2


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
    run, names = [s for s in steps if "run_pester.ps1" in s.get("run", "")]
    # Windows PowerShell, not pwsh, and a failure isn't ignored.
    for step in (run, names):
        assert step["shell"] == "powershell"
        assert "continue-on-error" not in step
    assert "tests/deploy/windows" in run["run"]
    (install,) = [s for s in steps if "Expand-Archive" in s.get("run", "")]
    # The hash is compared before the package is unpacked.
    script = install["run"]
    assert script.index("$env:PESTER_SHA256") < script.index("Expand-Archive")
    assert "Get-FileHash" in script[: script.index("Expand-Archive")]
