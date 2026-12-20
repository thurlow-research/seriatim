"""Tests for the test-quality screen, tools/ci/test_quality.py (#325, SPEC REQ-63)."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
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


PAD = "# padding so that git sees a rename\n" * 20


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


def mark(src: str) -> list[str]:
    return [tq.mark_of(c) for _, c in sorted(tq.comments(src).items())]


def test_marker_needs_a_reason_and_an_issue():
    assert mark("x  # quality-ok: needed for the race #325\n") == ["ok"]
    assert mark("x  # quality-ok\n") == ["bare"]
    assert mark("x  # quality-ok: no issue\n") == ["bare"]
    assert mark("x  # quality-ok: #12\n") == ["bare"]
    assert mark("x\n") == []


def test_findings_skip_marked_lines_and_report_bare_ones():
    src = (
        "def test_a():\n"
        '    assert a == "the thing went wrong"  # quality-ok: spec text #1\n'
        '    assert b == "the other thing"  # quality-ok\n'
        '    assert c == "a third thing"\n'
    )
    counts, errors = tq.findings("t.py", src)
    expected = ['t.py::W1::[test_a] assert c == "a third thing"']
    assert list(counts) == expected
    assert len(errors) == 1


def test_the_baseline_allows_existing_findings_and_fails_new_ones(tmp_path, monkeypatch):
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    (tmp_path / "t.py").write_text(WORDING_EQ + "\n" + WORDING_EQ.replace("test_a", "test_b"))
    k = '[test_a] assert msg == "the thing went wrong"'
    b = '[test_b] assert msg == "the thing went wrong"'
    base = {f"t.py::W1::{k}": 1, f"t.py::W1::{b}": 1}
    assert tq.check(["t.py"], {}, base) == []
    assert len(tq.check(["t.py"], {}, {f"t.py::W1::{k}": 1})) == 1
    assert len(tq.check(["t.py"], {}, {})) == 2


def test_a_valid_exemption_absent_from_the_baseline_passes_the_whole_gate(tmp_path, monkeypatch):
    """#391 F8: a `match=` the added code excuses is neither a drift nor a PR-check error."""
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/__init__.py").write_text("")
    (tmp_path / "pkg/m.py").write_text('raise ValueError("bad value")\n')
    (tmp_path / "tests/t.py").write_text("from pkg import m\n" + MATCH)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "x")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.tree_drift({}) == []  # excused by the code: no baseline entry needed
    assert tq.tree_drift({"tests/t.py::W1::[test_a] gone": 1}) != []  # a stale entry is drift


def test_the_snapshot_allows_a_match_the_code_excuses_but_not_a_stale_entry():
    base = {"t.py::W1::a": 1}
    one, none = tq.Counter({"t.py::W1::a": 1}), tq.Counter()
    extra = tq.Counter({"t.py::W1::a": 1, "t.py::W1::match='x y'": 1})
    assert tq.snapshot_drift(base, extra, one) == []  # the extra finding is excused by code
    assert tq.snapshot_drift(base, extra, extra) != []  # not excused: a new finding
    assert tq.snapshot_drift(base, none, none) != []  # stale entry
    assert tq.snapshot_drift(base, tq.Counter({"t.py::W1::a": 2}), one) != []  # count drift


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_main_checks_only_the_files_the_change_touches(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests/old.py").write_text(WORDING_EQ)
    (tmp_path / "pkg/m.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tests/new.py").write_text("from pkg import m\n" + MATCH)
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


def test_a_dotted_target_is_judged_by_its_target_not_by_a_string_value():
    base = "def test_a(monkeypatch):\n    monkeypatch.setattr("
    assert rules(base + '"pkg.mod._hidden", "x")\n') == ["P1"]
    assert rules(base + '"pkg.mod.shown", "_x")\n') == []
    assert rules('def test_a():\n    setattr(mod, name="_x", value=1)\n') == ["P1"]


def test_wording_inside_a_list_or_an_f_string_is_found():
    assert rules('def test_a():\n    assert out == ["the thing went wrong"]\n') == ["W1"]
    assert rules('def test_a():\n    assert out == f"the thing went {x}"\n') == ["W1"]
    assert rules('def test_a():\n    assert out == [1, "ok"]\n') == []


def test_match_is_judged_only_on_raises_and_warns_and_ignores_anchors():
    assert rules('def test_a():\n    other(match="the thing went wrong")\n') == []
    anchored = 'def test_a():\n    with pytest.raises(E, match="^bad value$"):\n        f()\n'
    assert rules(anchored, 'raise E("bad value")') == []
    assert rules(anchored) == ["W1"]
    warns = 'def test_a():\n    with pytest.warns(W, match="bad value"):\n        f()\n'
    assert rules(warns) == ["W1"]


def test_a_marker_inside_a_string_is_not_a_marker():
    assert mark('x = "long # quality-ok: a #1"\n') == []
    assert mark("x = (  # quality-ok: spec text #2\n)\n") == ["ok"]
    assert mark("x = (\n    1\n) == y  # quality-ok\n") == ["bare"]
    triple = 'x = """\nassert a == "the thing went wrong"  # quality-ok\n"""\n'
    assert mark(triple) == []


def test_a_nested_helper_in_a_test_and_a_testing_helper_are_both_judged_as_helpers():
    nested = "def test_a():\n    def h(x):\n        if x is None:\n            raise E()\n"
    assert rules(nested) == ["S1"]
    assert rules(STUB.replace("helper", "testing_helper")) == ["S1"]


def make_repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tools/ci").mkdir(parents=True)
    (tmp_path / "tests/old_test.py").write_text(PAD + WORDING_EQ)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    return git(tmp_path, "rev-parse", "HEAD")


def test_a_renamed_and_edited_file_is_checked_under_its_old_baseline(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    git(tmp_path, "mv", "tests/old_test.py", "tests/new_test.py")
    (tmp_path / "tests/new_test.py").write_text(PAD + WORDING_EQ + "\n" + MATCH)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "rename")
    head = git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.changed_tests(base, head) == {"tests/new_test.py": "tests/old_test.py"}
    key = 'tests/old_test.py::W1::[test_a] assert msg == "the thing went wrong"'
    errors = tq.check(tq.changed_tests(base, head), {}, {key: 1})
    assert len(errors) == 1 and "bad value" in errors[0]


def test_a_change_cannot_add_to_its_own_baseline(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "tools/ci/test_quality_baseline.json")
    assert tq.base_baseline(base) == {}
    (tmp_path / "tools/ci/test_quality_baseline.json").write_text('{"a": 1}')
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "baseline")
    later = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tools/ci/test_quality_baseline.json").write_text('{"a": 2}')
    assert tq.base_baseline(later) == {"a": 1}


def test_all_lists_and_write_baseline_writes_the_findings(tmp_path, monkeypatch, capsys):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/t.py").write_text(WORDING_EQ)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "b.json")
    assert tq.main(["--all"]) == 0
    assert capsys.readouterr().out.startswith("1 tests/t.py::W1::")
    assert tq.main(["--write-baseline"]) == 0
    written = list(json.loads((tmp_path / "b.json").read_text()))
    expected = ['tests/t.py::W1::[test_a] assert msg == "the thing went wrong"']
    assert written == expected


def raises_with(pattern: str) -> str:
    return f"def test_a():\n    with pytest.raises(E, match={pattern!r}):\n        f()\n"


def test_a_regex_or_empty_match_is_not_a_literal_change():
    assert rules(raises_with("^$"), "anything") == ["W1"]
    assert rules(raises_with(""), "anything") == ["W1"]
    assert rules(raises_with(r"bad \d"), "bad d") == ["W1"]
    assert rules(raises_with("bad value"), "raise E('bad value')") == []


def test_wording_matches_only_the_code_the_test_names(tmp_path, monkeypatch):
    added = {"pkg/other.py": "raise E('bad value')", "pkg/mod.py": "raise E('else')"}
    want = "raise E('else')"  # quality-ok: source text, not a message #325
    assert tq.added_for("import pkg.mod\n", added) == want
    assert tq.added_for("x = 1\n", added) == ""
    want = "raise E('bad value')"  # quality-ok: source text, not a message #325
    assert tq.added_for("from pkg import other\n", added) == want
    assert tq.added_for("from pkg.other import f\n", added) == want
    assert tq.added_for("def test_a():\n    patch('pkg.other.f')\n", added) == want
    init = {"pkg/sub/__init__.py": "x = 'init'"}
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "sub" / "__init__.py").write_text("")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.added_for("import pkg.sub\n", init) == "x = 'init'"
    assert tq.added_for("import sub\n", init) == ""  # `sub` is not a top-level module here


def test_a_partial_module_path_does_not_name_a_file(tmp_path, monkeypatch):
    """#391 F1: `first.mod` is not `second/first.py`; only the whole module path names a file."""
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    added = {"second/first.py": "raise E('invalid fixture')"}
    assert tq.added_for("import first.mod\nfirst.mod.read()\n", added) == ""
    assert tq.added_for("import second.first\n", added) != ""
    assert tq.added_for("import first\n", added) == ""


def test_a_mention_of_a_files_name_does_not_name_the_file():
    added = {"second/mod.py": "raise E('x')"}
    assert tq.added_for("import first.mod\n", added) == ""
    assert tq.added_for("# the mod module\nx = 'mod'\nmod = 1\n", added) == ""
    assert tq.added_for("from first import mod\n", added) == ""


def test_added_code_keeps_plus_lines_skips_comments_and_headers(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/m.py").write_text("# a comment: bad value\n++ b/evil.py\nraise E('v')\n")
    (tmp_path / "pkg/n.py").write_text("y = 'other'\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "code")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    added = tq.added_code(base, git(tmp_path, "rev-parse", "HEAD"))
    want = {
        "pkg/m.py": "++ b/evil.py\nraise E('v')",
        "pkg/n.py": "y = 'other'",
    }  # quality-ok: source text, not a message #325
    assert added == want


@pytest.mark.parametrize(
    "src",
    [
        'def test_a():\n    with patch(target="pkg.mod._hidden"):\n        pass\n',
        'def test_a():\n    with patch.object(target=mod, attribute="_hidden"):\n        pass\n',
        'def test_a(monkeypatch):\n    monkeypatch.setattr(target="pkg.mod._hidden", value=1)\n',
    ],
)
def test_keyword_patch_targets_are_flagged(src):
    assert rules(src) == ["P1"]


@pytest.mark.parametrize(
    "src",
    [
        'def test_a():\n    with patch("pkg.mod.public", name="_mock"):\n        pass\n',
        "def test_a():\n    with patch(target_var, _value):\n        pass\n",
        'def test_a():\n    with patch.object(target=mod, attribute="shown"):\n        pass\n',
    ],
)
def test_a_mock_name_or_replacement_value_is_not_the_target(src):
    assert rules(src) == []


def test_a_helper_nested_in_a_test_is_a_helper_and_a_test_in_a_helper_is_not():
    nested_test = (
        "def make():\n    def test_generated(x):\n        if x is None:\n            raise E()\n"
        "    return test_generated\n"
    )
    assert rules(nested_test) == []


def test_s1_sees_reversed_checks_and_raises_in_inner_blocks():
    reversed_check = "def helper(x):\n    if None is x:\n        raise E()\n"
    inner = "def helper(x):\n    if x is None:\n        if y:\n            raise E()\n"
    assert rules(reversed_check) == ["S1"]
    assert rules(inner) == ["S1"]
    nested_def = "def helper(x):\n    if x is None:\n        def g():\n            raise E()\n"
    assert rules(nested_def) == []


def test_a_bare_marker_is_an_error_even_with_no_finding_on_its_line():
    counts, errors = tq.findings("t.py", "def test_a():\n    assert result == 0  # quality-ok\n")
    assert not counts and len(errors) == 1


def test_a_marker_in_a_multi_line_string_is_not_a_marker_or_an_exemption():
    src = 'text = """\n# quality-ok\n"""\ndef test_a():\n    assert a == "the thing went wrong"\n'
    counts, errors = tq.findings("t.py", src)
    assert errors == [] and len(counts) == 1


def test_a_changed_path_git_would_quote_is_read_as_it_is(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    (tmp_path / "tests/test_caf\u00e9.py").write_text(WORDING_EQ)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "accented")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    paths = tq.changed_tests(base, git(tmp_path, "rev-parse", "HEAD"))
    assert paths == {"tests/test_caf\u00e9.py": "tests/test_caf\u00e9.py"}
    assert len(tq.check(paths, {}, {})) == 1


def test_a_rename_must_carry_its_baseline_entries_with_it(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    git(tmp_path, "mv", "tests/old_test.py", "tests/new_test.py")
    git(tmp_path, "commit", "-qam", "rename")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    paths = tq.changed_tests(base, git(tmp_path, "rev-parse", "HEAD"))
    line = '[test_a] assert msg == "the thing went wrong"'
    old_base = {f"tests/old_test.py::W1::{line}": 1}
    assert tq.check(paths, {}, old_base, {}) != []
    moved = {f"tests/new_test.py::W1::{line}": 1}
    assert tq.check(paths, {}, old_base, moved) == []
    # not a rename, so no allowance at all: the findings are new
    assert len(tq.check(["tests/new_test.py"], {}, old_base, moved)) == 1


def test_a_rewritten_file_git_shows_as_delete_and_add_has_no_allowance(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    git(tmp_path, "rm", "-q", "tests/old_test.py")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests/other_test.py").write_text(WORDING_EQ.replace("test_a", "test_b"))
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "rewrite")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    paths = tq.changed_tests(base, git(tmp_path, "rev-parse", "HEAD"))
    assert paths == {"tests/other_test.py": "tests/other_test.py"}
    assert len(tq.check(paths, {}, {})) == 1


def test_a_mapping_is_compared_for_wording_but_a_call_argument_is_not():
    assert rules('def test_a():\n    assert r == {"error": "the thing went wrong"}\n') == ["W1"]
    assert rules('def test_a():\n    assert r == [len("the thing went wrong")]\n') == []


def test_a_line_separator_in_a_string_does_not_shift_finding_lines():
    src = 'x = "a\u2028b"\ndef test_a():\n    assert a == "the thing went wrong"\n'
    counts, _ = tq.findings("t.py", src)
    want = [
        't.py::W1::[test_a] assert a == "the thing went wrong"'
    ]  # quality-ok: source text, not a message #325
    assert list(counts) == want


def test_a_byte_order_mark_is_not_a_syntax_error(tmp_path, monkeypatch):
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    (tmp_path / "t.py").write_bytes(b"\xef\xbb\xbf" + WORDING_SHORT.encode())
    assert tq.check(["t.py"], {}, {}) == []


def test_an_imported_alias_of_raises_is_judged_like_raises():
    aliased = (
        "from pytest import raises as expect_error\n"
        "def test_a():\n    with expect_error(E, match='the thing went wrong'):\n        f()\n"
    )
    assert rules(aliased) == ["W1"]
    other = "def test_a():\n    with expect_error(E, match='the thing went wrong'):\n        f()\n"
    assert rules(other) == []


def test_a_rename_cannot_grow_its_allowance(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    git(tmp_path, "mv", "tests/old_test.py", "tests/new_test.py")
    git(tmp_path, "commit", "-qam", "rename")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    paths = tq.changed_tests(base, git(tmp_path, "rev-parse", "HEAD"))
    line = '[test_a] assert msg == "the thing went wrong"'
    grown = {f"tests/new_test.py::W1::{line}": 5}
    old_base = {f"tests/old_test.py::W1::{line}": 1}
    assert tq.check(paths, {}, old_base, grown) != []


def test_main_reads_the_baseline_at_the_merge_base_and_the_head_baseline(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "tools/ci/test_quality_baseline.json")
    line = '[test_a] assert msg == "the thing went wrong"'
    (tmp_path / "tools/ci/test_quality_baseline.json").write_text(
        json.dumps({f"tests/old_test.py::W1::{line}": 1})
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "baseline")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "mv", "tests/old_test.py", "tests/new_test.py")
    git(tmp_path, "commit", "-qam", "rename without moving the baseline")
    assert tq.main(["--base", base, "--head", git(tmp_path, "rev-parse", "HEAD")]) == 1
    (tmp_path / "tools/ci/test_quality_baseline.json").write_text(
        json.dumps({f"tests/new_test.py::W1::{line}": 1})
    )
    git(tmp_path, "commit", "-qam", "move the baseline")
    assert tq.main(["--base", base, "--head", git(tmp_path, "rev-parse", "HEAD")]) == 0


def test_a_regex_is_not_a_literal_even_when_its_text_is_in_the_code():
    assert rules(raises_with("a.b"), "x = 'a.b'") == ["W1"]
    assert rules(raises_with(r"a\.b"), "x = 'a.b'") == []
    assert rules(raises_with(r"cost \$5"), "x = 'cost $5'") == []
    assert rules(raises_with(r"\$"), "x = 5") == ["W1"]
    assert rules(raises_with("a(b)"), "x = 'a(b)'") == ["W1"]


def test_a_literal_split_over_two_added_lines_is_not_excused():
    assert rules(raises_with("first\nsecond"), "first\nsecond") == ["W1"]
    assert rules(raises_with("first"), "x = 'first'\ny = 2") == []


MULTILINE = "def test_a():\n    assert (\n        result ==\n        {!r}\n    )\n"


def test_a_changed_continuation_line_changes_the_key():
    old, _ = tq.findings("t.py", MULTILINE.format("the old wording here"))
    new, _ = tq.findings("t.py", MULTILINE.format("the new wording here"))
    assert set(old) != set(new)
    assert len(old) == 1 and "result ==" in next(iter(old))


def test_an_imported_alias_of_patch_is_a_patch():
    head = "from unittest.mock import patch as mock_patch\n"
    assert rules(head + "def test_a():\n    mock_patch('pkg._hidden')\n") == ["P1"]
    assert rules(head + "def test_a():\n    mock_patch.object(o, '_hidden')\n") == ["P1"]
    assert rules(head + "def test_a():\n    mock_patch('pkg.shown')\n") == []
    assert rules("def test_a():\n    mock_patch('pkg._hidden')\n") == []  # not imported


def test_a_conjunction_with_an_is_none_check_still_guards_the_raise():
    both = "def helper(x, y):\n    if x is None and y:\n        raise RuntimeError()\n"
    nested = "def helper(x, y):\n    if y and (x is None and y):\n        raise RuntimeError()\n"
    either = "def helper(x, y):\n    if x is None or y:\n        raise RuntimeError()\n"
    assert rules(both) == ["S1"]
    assert rules(nested) == ["S1"]
    assert rules(either) == []  # an `or` does not need the None check


def test_an_alias_binds_in_its_scope_and_only_as_a_bare_name():
    src = (
        "def test_a():\n    from pytest import raises as check\n"
        "    with check(E, match='expected detail'):\n        f()\n"
        "def test_b():\n    client.check('record', match='preferred category')\n"
        "    check('record', match='other category')\n"
    )
    assert [(ln, r) for ln, r in tq.scan(src)] == [(3, "W1")]
    top = "from pytest import raises as check\ndef test_b():\n    check(E, match='some detail')\n"
    assert rules(top) == ["W1"]


def test_a_starred_argument_shifts_the_private_name_lookup():
    star = "def test_a():\n    setattr(*args, '_hidden')\n"
    assert rules(star) == []
    assert rules("def test_a():\n    setattr(obj, '_hidden', *rest)\n") == ["P1"]
    assert rules("def test_a():\n    setattr(*args, name='_hidden')\n") == ["P1"]


def test_the_command_reads_the_head_commit_not_the_checkout(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/old.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tests/new.py").write_text(WORDING_EQ)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "change")
    head = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "checkout", "-q", base)  # a different tree: the new file is not there
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "none.json")
    assert tq.main(["--base", base, "--head", head]) == 1
    assert "tests/new.py" in capsys.readouterr().out
    git(tmp_path, "checkout", "-q", head)
    (tmp_path / "tests/new.py").write_text("x = 1\n")  # the checkout differs from the head
    assert tq.main(["--base", base, "--head", head]) == 1


def test_the_baseline_path_is_resolved_like_the_root():
    assert tq.BASELINE == tq.BASELINE.resolve()
    assert tq.BASELINE.relative_to(tq.ROOT).as_posix() == "tools/ci/test_quality_baseline.json"


def test_an_inline_comment_is_not_added_code(tmp_path, monkeypatch):
    """#391 F2: `def read():  # invalid fixture` adds no wording a test can assert on."""
    base = make_repo(tmp_path)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/m.py").write_text(
        "def read():  # invalid fixture\n    return 'a # b'  # trailing\n# whole line\n"
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "code")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    added = tq.added_code(base, git(tmp_path, "rev-parse", "HEAD"))
    want = {"pkg/m.py": "def read():  \n    return 'a # b'  "}  # quality-ok: source text #325
    assert added == want
    assert rules(raises_with("invalid fixture"), added["pkg/m.py"]) == ["W1"]
    string = "def read():\n    raise E('invalid fixture')  # why\n"
    assert (
        rules(raises_with("invalid fixture"), tq._code_only(string, {2: string.split("\n")[1]})[0])
        == []
    )


def test_a_shadowing_parameter_hides_an_outer_alias():
    """#391 F3."""
    head = "from pytest import raises as check\n"
    shadowed = head + "def test_client(check):\n    check(match='predicate')\n"
    assert rules(shadowed) == []
    local = head + "def test_client():\n    check = make()\n    check(match='predicate')\n"
    assert rules(local) == []
    genuine = head + "def test_a():\n    with check(E, match='some detail'):\n        f()\n"
    assert rules(genuine) == ["W1"]


def test_only_the_mock_patch_api_is_a_private_patch():
    """#391 F4: an HTTP client's `.patch("_route")` changes no attribute."""
    assert rules('def test_c(client):\n    client.patch("_route")\n') == []
    assert rules('from unittest import mock\n\ndef test_c():\n    mock.patch("pkg._hidden")\n') == [
        "P1"
    ]
    assert rules('def test_c():\n    unittest.mock.patch("pkg._hidden")\n') == ["P1"]
    assert rules('def test_c(client):\n    client.patch.object(o, "_x")\n') == []


def test_a_chained_is_none_comparison_is_a_none_check():
    """#391 F5."""
    chain = "def helper(x, y):\n    if x is None is y:\n        raise ValueError()\n"
    assert rules(chain) == ["S1"]
    plain = "def helper(x, y):\n    if x is None:\n        raise ValueError()\n"
    assert rules(plain) == ["S1"]
    other = "def helper(x, y):\n    if x is y:\n        raise ValueError()\n"
    assert rules(other) == []


def test_the_baseline_is_created_once_and_afterwards_only_shrinks_or_moves(
    tmp_path, monkeypatch, capsys
):
    """#391 F6: --write-baseline is the rollout; a refresh adds nothing."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/t.py").write_text(WORDING_EQ)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "b.json")
    assert tq.main(["--write-baseline"]) == 0
    assert tq.main(["--write-baseline"]) == 1  # now it exists: not a way to add allowances
    assert "--refresh-baseline" in capsys.readouterr().out
    k = 'tests/t.py::W1::[test_a] assert msg == "the thing went wrong"'
    total = tq.Counter({k: 1, "tests/t.py::W1::[test_b] new": 1})
    assert tq.refreshed({k: 3, "gone.py::W1::[x] y": 1}, total, {}) == {k: 1}  # shrunk; no new
    moved = tq.Counter({k.replace("t.py", "u.py"): 1})
    assert tq.refreshed({k: 1}, moved, {"tests/u.py": "tests/t.py"}) == {
        k.replace("t.py", "u.py"): 1
    }


def test_a_head_baseline_may_not_grow_beyond_the_base():
    base = {"tests/t.py::W1::[a] x": 1}
    assert tq.baseline_growth(base, {"tests/t.py::W1::[a] x": 1}, {}) == []
    assert tq.baseline_growth(base, {}, {}) == []
    assert tq.baseline_growth(base, {"tests/t.py::W1::[a] x": 2}, {}) != []
    assert tq.baseline_growth(base, {"tests/t.py::W1::[b] x": 1}, {}) != []
    moved = {"tests/u.py::W1::[a] x": 1}
    assert tq.baseline_growth(base, moved, {"tests/u.py": "tests/t.py"}) == []
    assert tq.baseline_growth(None, {"anything::W1::[a] x": 5}, {}) == []  # the rollout
    assert tq.baseline_growth({}, {"anything::W1::[a] x": 5}, {}) != []  # an empty one allows none


def test_a_finding_moved_to_another_test_is_a_new_finding():
    """#391 F9: the same assertion in test_b cannot borrow test_a's allowance."""
    old = "def test_a():\n    assert result == 'invalid fixture'\n\ndef test_b():\n    pass\n"
    new = "def test_a():\n    pass\n\ndef test_b():\n    assert result == 'invalid fixture'\n"
    before, _ = tq.findings("t.py", old)
    after, _ = tq.findings("t.py", new)
    assert set(before) != set(after)
    assert next(iter(after)).endswith("[test_b] assert result == 'invalid fixture'")


def test_a_changed_private_target_on_a_continuation_line_changes_the_key():
    """#391 F10."""
    call = (
        "def test_a(monkeypatch):\n    monkeypatch.setattr(\n"
        "        obj,\n        {!r},\n        1,\n    )\n"
    )
    old, _ = tq.findings("t.py", call.format("_before"))
    new, _ = tq.findings("t.py", call.format("_after"))
    assert set(old) != set(new)


def test_a_deleted_code_file_adds_nothing_and_is_not_read(tmp_path, monkeypatch):
    """#391 review: `+++ /dev/null` is no file at the head."""
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/gone.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "rm", "-q", "pkg/gone.py")
    git(tmp_path, "commit", "-qm", "delete")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.added_code(base, git(tmp_path, "rev-parse", "HEAD")) == {}


def test_a_match_an_earlier_change_made_valid_survives_an_edit_elsewhere_in_the_file():
    """#391 review: PR 2 edits another test in the file; PR 1's valid `match=` is not new."""
    source = "from pkg import m\n" + MATCH
    code = {"pkg/m.py": 'raise ValueError("bad value")'}
    base_has_it = (lambda p: source, lambda: code)
    assert tq.check(["t.py"], {}, {}, None, lambda p: source, base_has_it) == []
    assert tq.check(["t.py"], {}, {}, None, lambda p: source) != []  # no context: a new finding
    gone = (lambda p: source, lambda: {"pkg/m.py": "x = 1"})  # the code no longer says it
    assert tq.check(["t.py"], {}, {}, None, lambda p: source, gone) != []

    def missing(path):
        raise SystemExit("no such file at the base")

    assert tq.check(["t.py"], {}, {}, None, lambda p: source, (missing, lambda: code)) != []
    other = (lambda p: "from pkg import m\n", lambda: code)  # the base's file lacked the line
    assert tq.check(["t.py"], {}, {}, None, lambda p: source, other) != []


def test_refresh_needs_a_baseline_at_the_base_and_reads_it_there(tmp_path, monkeypatch, capsys):
    base = make_repo(tmp_path)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "tools/ci/test_quality_baseline.json")
    head = git(tmp_path, "rev-parse", "HEAD")
    assert tq.main(["--refresh-baseline", "--base", base, "--head", head]) == 1
    assert "rollout" in capsys.readouterr().out
    assert tq.base_baseline_or_none(base) is None


def test_main_fails_a_head_baseline_that_gains_an_entry(tmp_path, monkeypatch, capsys):
    """#391 review: the growth check is wired into the command."""
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tools/ci").mkdir(parents=True)
    (tmp_path / "tests/a.py").write_text("x = 1\n")
    baseline = tmp_path / "tools/ci/test_quality_baseline.json"
    baseline.write_text("{}")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tests/b.py").write_text("x = 2\n")
    baseline.write_text(json.dumps({"tests/untouched.py::W1::[test_a] y": 1}))
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "head")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", baseline)
    assert tq.main(["--base", base, "--head", git(tmp_path, "rev-parse", "HEAD")]) == 1
    assert "gains" in capsys.readouterr().out


def test_decorators_and_defaults_run_outside_the_function_that_shadows_an_alias():
    head = "from unittest.mock import patch as mp\n"
    assert rules(head + '@mp("pkg._x")\ndef test_a(mp):\n    pass\n') == ["P1"]
    cls = head + 'def test_a():\n    class C:\n        mp = 1\n    mp("pkg._x")\n'
    assert rules(cls) == ["P1"]  # a nested class's name does not hide the alias


def test_a_class_import_and_a_rebinding_do_not_make_a_raiser_and_attributes_are_not_raisers():
    """#391 F7: an alias imported in a class does not reach module-level calls or methods; a
    name the function rebinds is not the alias; `client.warns(match=...)` is not pytest."""
    leak = "class C:\n    from pytest import raises as check\n\ncheck(match='some detail')\n"
    assert rules(leak) == []
    method = (
        "class C:\n    from pytest import raises as check\n\n"
        "    def test_a(self):\n        check(match='x y')\n"
    )
    assert rules(method) == []
    body = (
        "class C:\n    from pytest import raises as check\n"
        "    with check(E, match='x y'):\n        pass\n"
    )
    assert rules(body) == ["W1"]
    rebound = (
        "def test_a():\n    from pytest import raises as check\n    check = other\n"
        "    check(match='detail')\n"
    )
    assert rules(rebound) == []
    assert rules("def test_a():\n    client.warns(match='preferred category')\n") == []
    assert rules("import pytest as pt\n\ndef test_a():\n    pt.raises(E, match='x y')\n") == ["W1"]
    assert rules("from pytest import raises\n\ndef test_a():\n    raises(E, match='x y')\n") == [
        "W1"
    ]


def test_a_module_alias_of_mock_patches_like_mock():
    """#391 F8."""
    for imp in ("import unittest.mock as mm\n", "from unittest import mock as mm\n"):
        assert rules(imp + "def test_a():\n    mm.patch.object(obj, '_detail')\n") == ["P1"]
        assert rules(imp + "def test_a():\n    mm.patch('pkg._detail')\n") == ["P1"]
    other = "def test_a():\n    mm.patch.object(obj, '_detail')\n"
    assert rules(other) == []  # `mm` is not imported as the mock module


def test_a_marker_on_the_match_keyword_covers_a_value_on_the_next_line():
    """#391 F9: the finding starts at the keyword."""
    src = (
        "def test_a():\n    with pytest.raises(E,\n"
        "        match=  # quality-ok: deliberate wording #325\n"
        "        'some detail'):\n        pass\n"
    )
    counts, errors = tq.findings("t.py", src)
    assert not counts and not errors


def test_a_changed_source_path_with_a_space_is_read(tmp_path, monkeypatch):
    """#391 F3: Git ends a `+++` header of such a path with a tab."""
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/odd name.py").write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "a")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "pkg/odd name.py").write_text("x = 1\ny = 'detail here'\n")
    git(tmp_path, "commit", "-qam", "b")
    head = git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.added_code(base, head) == {"pkg/odd name.py": "y = 'detail here'"}


def test_package_paths_come_from_the_head_tree_not_the_checkout(tmp_path, monkeypatch):
    """#391 F4: with `inits` the markers are the head's, whatever is checked out."""
    monkeypatch.setattr(tq, "ROOT", tmp_path)  # no __init__.py on disk
    added = {"project/pkg/mod.py": "x = 'tested wording'"}
    src = "import pkg.mod\n"
    assert tq.added_for(src, added, {"project/pkg"}) != ""
    assert tq.added_for(src, added, set()) == ""
    assert tq.head_inits  # exercised by the CLI test below


def test_head_inits_lists_the_head_packages(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a/b").mkdir(parents=True)
    (tmp_path / "a/__init__.py").write_text("")
    (tmp_path / "a/b/__init__.py").write_text("")
    (tmp_path / "a/c.py").write_text("")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "x")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.head_inits("HEAD") == {"a", "a/b"}


def test_refresh_refuses_a_checkout_that_is_not_the_head(tmp_path, monkeypatch, capsys):
    """#391 F5: the scan reads the working tree, so it must be the head."""
    base = make_repo(tmp_path)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "tools/ci/test_quality_baseline.json")
    (tmp_path / "tools/ci").mkdir(parents=True, exist_ok=True)
    tq.BASELINE.write_text("{}\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "baseline")
    mid = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "x.txt").write_text("1")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "later")
    assert tq.main(["--refresh-baseline", "--base", mid, "--head", mid]) == 1
    assert "check out --head" in capsys.readouterr().out
    assert base


def test_the_snapshot_keeps_the_per_test_module_filter(tmp_path, monkeypatch):
    """#391 F6: wording found only in a file the test never refers to excuses nothing."""
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/__init__.py").write_text("")
    (tmp_path / "pkg/m.py").write_text('raise ValueError("bad value")\n')
    (tmp_path / "tests/t.py").write_text("import other\n" + MATCH)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "x")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.tree_drift({}) != []
    (tmp_path / "tests/t.py").write_text("from pkg import m\n" + MATCH)
    assert tq.tree_drift({}) == []


def test_a_methods_decorator_and_default_see_the_class_aliases():
    """Self-review: a method's header runs in the class body; its body does not."""
    src = (
        "class TestX:\n    from unittest.mock import patch as p\n"
        "    from pytest import raises as r\n"
        "    @p('pkg._a')\n    def test_a(self, x=r(E, match='a b')):\n        p('pkg._c')\n"
    )
    assert rules(src) == ["P1", "W1"]


def test_w1_follows_the_binding_at_the_call_not_the_whole_function():
    """#391 F2: an alias is the alias until the function rebinds the name; the canonical
    `pytest` is not pytest when a parameter or local of that name hides it."""
    early = (
        "def test_a():\n    from pytest import raises as check\n"
        "    with check(E, match='bad value'):\n        f()\n    check = other\n"
    )
    assert rules(early) == ["W1"]
    late = early.replace("    check = other\n", "").replace(
        "    with check", "    check = other\n    with check"
    )
    assert rules(late) == []
    assert rules("def test_q(pytest):\n    pytest.raises(E, match='preferred category')\n") == []
    assert rules("def test_q():\n    pytest.raises(E, match='preferred category')\n") == ["W1"]


def test_p1_respects_a_shadowed_patch_and_an_unrelated_setattr_method():
    """#391 F5."""
    assert rules('def test_a(patch):\n    patch("example._value")\n') == []
    assert rules('def test_a():\n    patch("example._value")\n') == ["P1"]
    assert rules('def test_a(client):\n    client.setattr("config._name", 1)\n') == []
    assert rules('def test_a(setattr):\n    setattr(o, "_x", 1)\n') == []
    assert rules('def test_a():\n    setattr(o, "_x", 1)\n') == ["P1"]
    assert rules('def test_a(monkeypatch):\n    monkeypatch.setattr(o, "_x", 1)\n') == ["P1"]


def test_a_git_quoted_header_path_is_unquoted():
    """#391 F3."""
    assert tq._unquote('"b/we\\"ird.py"') == 'b/we"ird.py'
    assert tq._unquote('"b/t\\303\\251.py"') == "b/t\u00e9.py"
    assert tq._unquote("b/plain.py") == "b/plain.py"


@pytest.mark.skipif(sys.platform == "win32", reason="a quote is not allowed in a Windows file name")
def test_a_changed_source_name_with_a_quote_is_read(tmp_path, monkeypatch):
    base = make_repo(tmp_path)
    (tmp_path / 'we"ird.py').write_text("x = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "quoted")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert tq.added_code(base, git(tmp_path, "rev-parse", "HEAD")) == {'we"ird.py': "x = 1"}


def test_a_bare_marker_is_an_error_in_the_tree_scan_too(tmp_path, monkeypatch, capsys):
    """#391 F4."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/t.py").write_text("x = 1  # quality-ok\n")
    git(tmp_path, "init", "-q", "-b", "main")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    assert any("reason" in e for e in tq.tree_drift({}))
    assert tq.main(["--all"]) == 1
    out = capsys.readouterr().out
    assert "marker" in out  # quality-ok: a finding about the scanner's own text #325


def test_carried_findings_read_the_head_code_once(tmp_path, monkeypatch):
    """#391 F6: twelve unchanged findings are scanned once each side, not twelve times."""
    src = "".join(
        f"def test_{i}():\n    with pytest.raises(E, match='detail {i}'):\n        f()\n"
        for i in range(12)
    )
    real = tq.findings
    scans: list[str] = []

    def counting(path, source, added=""):
        scans.append(path)
        return real(path, source, added)

    monkeypatch.setattr(tq, "findings", counting)
    tq._findings_cached.cache_clear()
    reads = (lambda p: src, lambda: {"pkg/mod.py": "x"})
    tq.check({"tests/t.py": "tests/t.py"}, {}, {}, None, lambda p: src, reads)
    assert len(scans) <= 4  # the head's file, the base's, and the head's with the code: once


def test_a_header_sees_the_enclosing_scope_and_a_shadowed_mock_is_not_the_module():
    """#391 self-review: a default runs outside the function whose parameter hides pytest."""
    src = "import pytest\ndef test_a(pytest, x=pytest.raises(E, match='bad value')):\n    pass\n"
    assert rules(src) == ["W1"]
    assert rules('def test_c(mock):\n    mock.patch("pkg._hidden")\n') == []


def test_the_first_baseline_grandfathers_findings_the_base_tree_had(tmp_path, monkeypatch):
    """#391 F7: with no baseline at the base, an old finding in a touched test is not new."""
    base = make_repo(tmp_path)
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    monkeypatch.setattr(tq, "BASELINE", tmp_path / "tools/ci/test_quality_baseline.json")
    (tmp_path / "tests/old_test.py").write_text(
        PAD + WORDING_EQ + "\ndef test_b():\n    assert 1\n"
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "touch an old test")
    head = git(tmp_path, "rev-parse", "HEAD")
    assert tq.main(["--base", base, "--head", head]) == 0
    assert tq.tree_counts_at(base)


def test_the_ci_job_runs_the_screen_on_pull_requests_and_the_roll_up_requires_it():
    """#431: a job named test-quality runs the scanner for pull requests only, and `ci`
    lists it (a skipped run is allowed only on a push)."""
    import yaml

    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(text)["jobs"]
    job = jobs["test-quality"]
    # `${{ ... }}` around an `if` is optional in GitHub Actions: both forms mean the same.
    condition = re.sub(r"^\$\{\{(.*)\}\}$", r"\1", job["if"].replace(" ", ""))
    assert condition == "github.event_name=='pull_request'"
    # the scanner needs both ends of the PR: without --head it exits 1 and checks nothing
    scan = r'test_quality\.py\s+--base\s+"\$BASE_SHA"\s+--head\s+"\$HEAD_SHA"'
    assert any(re.search(scan, s.get("run", "")) for s in job["steps"])
    assert "test-quality" in jobs["ci"]["needs"]


def _roll_up_exit(event: str, test_quality_result: str) -> int:
    """Run the `ci` roll-up's own script as the workflow does, with every other job green."""
    import yaml

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    run = "\n".join(s.get("run", "") for s in jobs["ci"]["steps"])
    # any delimiter the shell accepts, quoted or not: not only word characters (`ROLL-UP`)
    heredoc = re.search(r"<<-?\s*(['\"]?)([^\s'\"]+)\1[^\n]*\n(.*?)\n\s*\2(?:\n|$)", run, re.DOTALL)
    assert heredoc, "the roll-up no longer carries its script as a heredoc"
    script = heredoc.group(3)
    needs = {job: {"result": "success"} for job in jobs["ci"]["needs"]}
    needs["test-quality"]["result"] = test_quality_result
    env = {**os.environ, "NEEDS": json.dumps(needs), "EVENT": event}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", textwrap.dedent(script)],
        env=env,
        capture_output=True,
        text=True,
    )
    return proc.returncode


@pytest.mark.parametrize(
    ("event", "result", "passes"),
    [
        ("pull_request", "success", True),
        ("pull_request", "failure", False),
        ("pull_request", "cancelled", False),
        ("pull_request", "skipped", False),
        ("push", "skipped", True),
        ("push", "failure", False),
    ],
)
def test_the_roll_up_outcome_for_the_test_quality_job(event, result, passes):
    """#431: a skipped screen passes the roll-up on a push to main only, never on a pull request."""
    assert (_roll_up_exit(event, result) == 0) is passes


def test_the_committed_baseline_is_json_with_positive_counts_the_tests_still_produce():
    data = json.loads(tq.BASELINE.read_text())
    assert isinstance(data, dict)  # an empty baseline is valid once every finding is cleaned up
    assert all(isinstance(n, int) and n > 0 for n in data.values())
    # Only the tests decide this: `tree_drift` also reads production code (it excuses findings the
    # code satisfies), so a production-only change could fail it with every test untouched.
    bad: list[str] = []
    fresh = tq.scan_tree(errors=bad)
    assert bad == []
    # REQ-63: the counts are exact, so a recorded count that is too high (a cleaned-up finding) or
    # too low (one that would later be charged to an unrelated edit) both fail here.
    assert {k: fresh.get(k, 0) for k in data if fresh.get(k, 0) != data[k]} == {}
    # ...and a live finding the baseline omits must be one the code in the tree excuses (a `match=`
    # a PR changed): otherwise it would be charged to a later unrelated edit of its file. This
    # half reads production code, but only to excuse a finding, never to add one.
    excused = tq.scan_tree(tq.code_texts())
    assert {k: n for k, n in excused.items() if n > data.get(k, 0)} == {}
