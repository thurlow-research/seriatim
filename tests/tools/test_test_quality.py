"""Tests for the test-quality screen, tools/ci/test_quality.py (#325, SPEC REQ-63)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("test_quality", ROOT / "tools/ci/test_quality.py")
tq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tq)

WORDING_EQ = 'def test_a():\n    assert msg == "the thing went wrong"\n'
WORDING_SHORT = 'def test_a():\n    assert msg == "ok"\n    assert x == "a b"\n'
MATCH = 'def test_a():\n    with pytest.raises(ValueError, match="bad value"):\n        f()\n'
PATCH_PRIVATE = [
    'def test_a(monkeypatch):\n    monkeypatch.setattr(mod, "_hidden", 1)\n',
    'def test_a(monkeypatch):\n    monkeypatch.setattr("pkg.mod._hidden", 1)\n',
    'def test_a():\n    setattr(obj, "_hidden", 1)\n',
    'def test_a():\n    with patch("pkg.mod._hidden"):\n        pass\n',
    'def test_a():\n    with patch.object(obj, "_hidden"):\n        pass\n',
]
PATCH_PUBLIC = [
    'def test_a(monkeypatch):\n    monkeypatch.setattr(mod, "shown", 1)\n',
    'def test_a(monkeypatch):\n    monkeypatch.setattr("pkg.mod.shown", 1)\n',
    'def test_a(monkeypatch):\n    monkeypatch.setattr(mod, "__file__", 1)\n',
    'def test_a():\n    with patch("pkg.mod.shown"):\n        pass\n',
    'def test_a():\n    with other.object(obj, "_hidden"):\n        pass\n',
    "def test_a():\n    setattr(obj)\n",
]
NEW = "def test_a():\n    x = Thing.__new__(Thing)\n"
STUB = "def helper(x):\n    if x is None:\n        raise RuntimeError()\n"
STUB_IN_TEST = "def test_a(x):\n    if x is None:\n        raise RuntimeError()\n"
STUB_OTHER = (
    "def helper(x):\n    if x is not None:\n        raise RuntimeError()\n"
    "    if x == 1:\n        raise E()\n"
)


def rules(src: str, added: str = "") -> list[str]:
    return [r for _, r in tq.scan(src, added)]


def test_a_string_over_twelve_chars_with_a_space_is_wording():
    assert rules(WORDING_EQ) == ["W1"]


def test_short_or_spaceless_strings_are_not_wording():
    assert rules(WORDING_SHORT) == []
    assert rules('def test_a():\n    assert x == "nospacesatall!"\n') == []


def test_match_is_wording_unless_the_changed_code_has_the_literal():
    assert rules(MATCH) == ["W1"]
    assert rules(MATCH, 'raise ValueError("bad value")') == []
    assert (
        rules('def test_a():\n    with pytest.raises(E, match="a\\\\.b"):\n        f()\n', "a.b")
        == []
    )
    assert rules("def test_a():\n    with pytest.raises(E, match=PAT):\n        f()\n") == ["W1"]


@pytest.mark.parametrize("src", PATCH_PRIVATE)
def test_private_patch_targets_are_flagged(src):
    assert rules(src) == ["P1"]


@pytest.mark.parametrize("src", PATCH_PUBLIC)
def test_public_and_dunder_patch_targets_pass(src):
    assert rules(src) == []


def test_new_is_flagged():
    assert rules(NEW) == ["N1"]


def test_a_none_stub_raising_in_a_helper_is_flagged_but_not_in_a_test():
    assert rules(STUB) == ["S1"]
    assert rules(STUB_IN_TEST) == []
    assert rules(STUB_OTHER) == []


def test_marker_needs_a_reason_and_an_issue():
    assert tq.annotated("x  # quality-ok: needed for the race #325") == "ok"
    assert tq.annotated("x  # quality-ok") == "bare"
    assert tq.annotated("x  # quality-ok: no issue") == "bare"
    assert tq.annotated("x  # quality-ok: #12") == "bare"
    assert tq.annotated("x") == ""


def test_findings_skip_marked_lines_and_report_bare_ones():
    src = (
        "def test_a():\n"
        '    assert a == "the thing went wrong"  # quality-ok: spec text #1\n'
        '    assert b == "the other thing"  # quality-ok\n'
        '    assert c == "a third thing"\n'
    )
    counts, errors = tq.findings("t.py", src)
    assert list(counts) == ['t.py::W1::assert c == "a third thing"']
    assert len(errors) == 1


def test_the_baseline_allows_existing_findings_and_fails_new_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    (tmp_path / "t.py").write_text(WORDING_EQ + "\n" + WORDING_EQ.replace("test_a", "test_b"))
    k = 'assert msg == "the thing went wrong"'
    base = {f"t.py::W1::{k}": 2}
    assert tq.check(["t.py"], "", base) == []
    assert len(tq.check(["t.py"], "", {f"t.py::W1::{k}": 1})) == 1
    assert len(tq.check(["t.py"], "", {})) == 1


def test_the_committed_baseline_covers_every_current_test_file():
    baseline = json.loads(tq.BASELINE.read_text())
    assert tq.check(tq.test_files(), "", baseline) == []


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def test_main_checks_only_the_files_the_change_touches(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests/old.py").write_text(WORDING_EQ)
    (tmp_path / "pkg/m.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tests/new.py").write_text(MATCH)
    (tmp_path / "pkg/m.py").write_text('raise ValueError("bad value")\n')
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "change")
    head = git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "none.json")
    assert tq.main(["--base", base, "--head", head]) == 0
    assert capsys.readouterr().out.startswith("test-quality: 1 changed")
    (tmp_path / "tests/new.py").write_text(WORDING_EQ)
    git(tmp_path, "commit", "-qam", "worse")
    head = git(tmp_path, "rev-parse", "HEAD")
    assert tq.main(["--base", base, "--head", head]) == 1


def test_main_rejects_a_missing_or_malformed_sha(capsys):
    assert tq.main([]) == 1
    assert tq.main(["--base", "main", "--head", "x"]) == 1
