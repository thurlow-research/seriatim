"""Tests for tools/ci/bats_td.py and the bats report's path into td-test-ids (#752)."""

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


bats_td = load("bats_td")
td_test_ids = load("td_test_ids")


def report(*cases: tuple[str, str]) -> str:
    """A report shaped as bats' junit formatter writes it: (test name, child element)."""
    body = "".join(
        f'<testcase classname="a.bats" name="{name}">{child}</testcase>' for name, child in cases
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuites><testsuite name="a.bats">{body}</testsuite></testsuites>'
    )


def converted(tmp_path: Path, text: str, *extra: str) -> tuple[int, Path]:
    source, target = tmp_path / "report.xml", tmp_path / "junit-bats.xml"
    source.write_text(text, encoding="utf-8")
    return bats_td.main([str(source), str(target), *extra]), target


def test_the_id_shape_matches_td_test_ids() -> None:
    assert bats_td.ID_RE.pattern == td_test_ids.ID_RE.pattern


@pytest.mark.parametrize(
    "name, ids",
    [
        ("[MC1] a good node passes", ["MC1"]),
        ("[MC2] [MC3]listeners", ["MC2", "MC3"]),
        ("[MC2][MC2] twice", ["MC2"]),
        ("[string] [MC1] later", []),
        ("mentions [MC1] later", []),
        ("", []),
    ],
)
def test_ids_are_read_from_the_start_of_a_name(name: str, ids: list[str]) -> None:
    assert bats_td.test_ids(name) == ids


@pytest.mark.td("BT1")
def test_only_a_passing_bats_test_discharges_its_id(tmp_path: Path) -> None:
    code, out = converted(
        tmp_path,
        report(
            ("[MC1] passes", ""),
            ("[MC2] fails", '<failure type="failure">x</failure>'),
            ("[MC3] skips", "<skipped>why</skipped>"),
            ("[MC4] errors", "<error/>"),
            ("no id", ""),
        ),
    )
    assert code == 0
    passed, other, count = td_test_ids.junit_results(out)
    assert set(passed) == {"MC1"}
    assert set(other) == {"MC2", "MC3", "MC4"}
    assert count == 5


@pytest.mark.parametrize("ids, code", [(["MC1"], 0), (["MC1", "MC2"], 1), (["MC2"], 1)])
def test_expect_requires_exactly_the_passing_ids(tmp_path: Path, ids: list[str], code: int) -> None:
    text = report(("[MC1] passes", ""), ("[MC2] fails", "<failure/>"))
    assert converted(tmp_path, text, "--expect", *ids)[0] == code


BAD = [None, "", "<testsuites><testsuite>", "<testsuites/>"]
BAD_IDS = ["missing", "empty", "truncated", "no cases"]


@pytest.mark.td("BT1")
@pytest.mark.parametrize("text", BAD, ids=BAD_IDS)
def test_a_bad_bats_report_fails_and_writes_nothing(tmp_path: Path, text: str | None) -> None:
    source, target = tmp_path / "report.xml", tmp_path / "junit-bats.xml"
    if text is not None:
        source.write_text(text, encoding="utf-8")
    assert bats_td.main([str(source), str(target)]) == 1
    assert not target.exists()


@pytest.mark.td("BT1")
@pytest.mark.parametrize("text", BAD, ids=BAD_IDS)
def test_a_bad_bats_report_fails_td_test_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    text: str | None,
) -> None:
    good = tmp_path / "junit.xml"
    good.write_text('<testsuites><testsuite><testcase name="t"/></testsuite></testsuites>')
    bats = tmp_path / "junit-bats.xml"
    if text is not None:
        bats.write_text(text, encoding="utf-8")
    monkeypatch.delenv("NEEDS", raising=False)
    monkeypatch.setenv("EVENT", "push")
    monkeypatch.chdir(ROOT)
    assert td_test_ids.main(["--junit", str(good), "--junit", str(bats)]) == 1
    assert "junit-bats.xml" in capsys.readouterr().out


def workflow() -> dict[str, Any]:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    found: dict[str, Any] = yaml.safe_load(text)
    return found


def test_the_macos_leg_runs_a_pinned_bats_on_the_system_bash() -> None:
    assert re.fullmatch(r"[0-9a-f]{40}", workflow()["env"]["BATS_COMMIT"])
    steps = workflow()["jobs"]["test"]["steps"]
    (install,) = [s for s in steps if "bats-core/bats-core" in s.get("run", "")]
    assert "$BATS_COMMIT" in install["run"]
    run, names = [s for s in steps if "/bin/bats" in s.get("run", "")]
    for step in (install, run, names):
        assert "'macOS'" in step["if"]
        assert "continue-on-error" not in step
    for step in (run, names):
        # /bin first, so that bats' own `env bash` is the system's 3.2.
        assert 'PATH="/bin:$PATH" /bin/bash' in step["run"]  # quality-ok: a command line #752
    assert "tests/deploy/macos" in run["run"]
    assert "tests/tools/bats_names" in names["run"]
    assert "--expect ZZ1 ZZ2 ZZ3" in names["run"]  # quality-ok: the step's arguments #752


def test_the_macos_leg_uploads_the_report_td_test_ids_reads() -> None:
    jobs = workflow()["jobs"]
    (upload,) = [s for s in jobs["test"]["steps"] if s.get("with", {}).get("name") == "junit-bats"]
    assert "!cancelled()" in upload["if"]
    assert "'macOS'" in upload["if"]
    assert "continue-on-error" not in upload
    assert upload["with"]["if-no-files-found"] == "error"
    reader = jobs["td-test-ids"]["steps"]
    assert [s for s in reader if s.get("with", {}).get("name") == "junit-bats"]
