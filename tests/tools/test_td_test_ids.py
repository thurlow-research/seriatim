"""Tests for tools/ci/td_test_ids.py and the td marker hook (SPEC REQ-60, REQ-63; #16)."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


td_test_ids = load(ROOT / "tools" / "ci" / "td_test_ids.py", "td_test_ids")
hooks = load(ROOT / "tests" / "conftest.py", "td_hooks")

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

ADR = (
    "# ADR\n\n## 9. Evaluation\n\nx\n\n## 10. Slice plan\n\n| slice | files |\n|---|---|\n"
    "| **S0a** Tooling | x |\n| **S1** Gate | `node/` |\n\n## Appendix A\n\nx\n"
)


def td_text(ids: list[str], enforced: str | None = "no", extra: str = "") -> str:
    flag = f"\nEnforced: {enforced}\n" if enforced is not None else ""
    rows = "".join(f"| {i} | does {i} | 1 |\n" for i in ids)
    table = "| id | test | REQ |\n|---|---|---|\n"
    return f"# TD\n\n**Status:** x.\n{flag}\n## 8. Tests\n\n{table}{rows}{extra}"


def junit(cases: list[tuple[str, list[str], str | None]]) -> str:
    """cases: (name, ids, outcome element or None for a pass)."""
    body = ""
    for name, ids, outcome in cases:
        props = "".join(f'<property name="td" value="{i}"/>' for i in ids)
        out = f"<{outcome}/>" if outcome else ""
        props = f"<properties>{props}</properties>"
        body += f'<testcase classname="t" name="{name}">{props}{out}</testcase>'
    return f'<testsuites><testsuite name="pytest">{body}</testsuite></testsuites>'


# --- parsing ------------------------------------------------------------------------------


def test_parse_td_reads_ids_slice_and_flag():
    td = td_test_ids.parse_td("TD-slice-4a.md", td_text(["C1", "K-OAS1", "HL4"], "yes"))
    assert (td.name, td.slice, td.enforced) == ("TD-slice-4a", "S4a", True)
    assert list(td.ids) == ["C1", "K-OAS1", "HL4"]


def test_parse_td_ignores_other_tables():
    extra = "\n| # | file |\n|---|---|\n| 1 | `x.py` |\n"
    assert list(td_test_ids.parse_td("TD-slice-1.md", td_text(["C1"], extra=extra)).ids) == ["C1"]


@pytest.mark.parametrize(
    "filename, text, message",
    [
        ("TD-slice-1.md", td_text(["C1"], None), "exactly one 'Enforced"),
        ("TD-slice-1.md", td_text(["C1"]) + "\nEnforced: no\n", "exactly one 'Enforced"),
        ("TD-slice-1.md", td_text(["C1"], "maybe"), "must be 'yes' or 'no'"),
        ("TD-slice-1.md", td_text(["C1"], "Yes"), "must be 'yes' or 'no'"),
        ("TD-slice-1.md", "\n" * 25 + td_text(["C1"]), "within the first 20"),
        ("TD-slice-1.md", "# TD\n\nEnforced: no\n\nno tables\n", "no test table"),
        ("TD-slice-1.md", "Enforced: no\n| id | test |\n| C1 | x |\n", "no separator"),
        ("TD-slice-1.md", "Enforced: no\n| id | test |\n", "no separator"),
        ("TD-slice-1.md", td_text(["C1", "c2"]), "'c2' is not a test ID"),
        ("TD-slice-1.md", td_text(["C1", "**C2**"]), "is not a test ID"),
        ("TD-slice-1.md", td_text(["C1", "C1"]), "C1 is listed twice"),
        ("TD-slice-one.md", td_text(["C1"]), "not a TD-slice-<N>.md name"),
    ],
)
def test_parse_td_is_strict(filename, text, message):
    with pytest.raises(td_test_ids.CheckError, match=message):
        td_test_ids.parse_td(filename, text)


def test_base_td_without_flag_counts_as_not_enforced():
    td = td_test_ids.parse_td("TD-slice-1.md", td_text(["C1"], None), require_flag=False)
    assert td.enforced is False
    with pytest.raises(td_test_ids.CheckError, match="must be"):
        td_test_ids.parse_td("TD-slice-1.md", td_text(["C1"], "on"), require_flag=False)


def write_docs(root: Path, tds: dict[str, str], adr: str = ADR) -> None:
    design = root / "docs" / "design"
    design.mkdir(parents=True, exist_ok=True)
    for old in design.glob("TD-slice-*.md"):
        old.unlink()
    for name, text in tds.items():
        (design / name).write_text(text)
    (root / "docs" / "adr").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "adr" / "ADR-001-architecture.md").write_text(adr)


def test_load_tds_needs_an_adr_row_and_unique_ids(tmp_path):
    design, adr = (
        tmp_path / "docs" / "design",
        tmp_path / "docs" / "adr" / "ADR-001-architecture.md",
    )
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"]), "TD-slice-0a.md": td_text(["T1"])})
    assert [t.name for t in td_test_ids.load_tds(design, adr)] == ["TD-slice-0a", "TD-slice-1"]
    write_docs(tmp_path, {"TD-slice-2.md": td_text(["C1"])})
    with pytest.raises(td_test_ids.CheckError, match="S2 has no row"):
        td_test_ids.load_tds(design, adr)
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"]), "TD-slice-0a.md": td_text(["C1"])})
    with pytest.raises(td_test_ids.CheckError, match="C1 is listed in both"):
        td_test_ids.load_tds(design, adr)


def test_load_tds_reads_slice_rows_from_section_10_only(tmp_path):
    # #254 F36-B: an S99 row outside §10's slice plan doesn't schedule TD-slice-99.
    design, adr = (
        tmp_path / "docs" / "design",
        tmp_path / "docs" / "adr" / "ADR-001-architecture.md",
    )
    appendix = ADR + "| **S99** Appendix row | x |\n"
    before = "## 3. Decisions\n\n| **S99** Early row | x |\n\n" + ADR
    for text in (appendix, before):
        write_docs(tmp_path, {"TD-slice-99.md": td_text(["Z1"])}, adr=text)
        with pytest.raises(td_test_ids.CheckError, match="S99 has no row"):
            td_test_ids.load_tds(design, adr)
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"])}, adr=ADR.replace("## 10.", "## 11."))
    with pytest.raises(td_test_ids.CheckError, match="exactly one '## 10.' section.*has 0"):
        td_test_ids.load_tds(design, adr)


def test_plan_slices_reads_only_the_slice_plan_table(tmp_path):
    # #254 F1: another table inside §10 supplies no slices.
    design, adr = (
        tmp_path / "docs" / "design",
        tmp_path / "docs" / "adr" / "ADR-001-architecture.md",
    )
    deps = "| depends on | x |\n|---|---|\n| **S99** Dependency row | x |\n\n"
    before = ADR.replace("| slice |", deps + "| slice |")
    after = ADR.replace("\n\n## App", "\n\n" + deps + "## App")
    for text in (before, after):
        assert td_test_ids.plan_slices(text) == {"S0a", "S1"}
        write_docs(tmp_path, {"TD-slice-99.md": td_text(["Z1"])}, adr=text)
        with pytest.raises(td_test_ids.CheckError, match="S99 has no row"):
            td_test_ids.load_tds(design, adr)
    table = ADR[ADR.index("| slice") : ADR.index("\n\n## App")]
    assert td_test_ids.plan_slices(ADR.replace("| slice |", "| Slice |")) == {"S0a", "S1"}
    no_plan = ADR.replace("| slice |", "| step |")
    two_plans = ADR.replace("\n\n## App", f"\n\n{table}\n\n## App")
    for text, n in ((no_plan, 0), (two_plans, 2)):
        with pytest.raises(td_test_ids.CheckError, match=f"exactly one slice-plan table.*has {n}"):
            td_test_ids.plan_slices(text)


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_plan_slices_ignores_headings_in_fences(fence):
    # #254 F2: a fenced '## 10.' before the real one doesn't start the section, and a fenced
    # '## ' inside §10 doesn't end it; nor do fenced slice rows or tables count.
    early = (
        f"{fence}md\n## 10. Example heading\n| slice | x |\n|---|---|\n| **S99** x |\n{fence}\n\n"
    )
    inside = f"{fence}\n## Example heading\n| **S98** x |\n{fence}\n\n"
    text = ADR.replace("## 9.", early + "## 9.").replace("| slice |", inside + "| slice |")
    assert td_test_ids.plan_slices(text) == {"S0a", "S1"}
    # A fence left open to the end of the file hides everything after it.
    # Nested: a shorter, other-character or info-string fence doesn't close the open block,
    # and an inline ```code``` line opens none.
    other = {"```": "~~~", "~~~": "```", "````": "```"}[fence]
    hidden = f"{fence}\n{other}\n{fence}py\n## Example heading\n| **S98** x |\n{fence}\n\n"
    inline = "```inline``` code\n\n"
    text = ADR.replace("| slice |", hidden + inline + "| slice |")
    assert td_test_ids.plan_slices(text) == {"S0a", "S1"}
    with pytest.raises(td_test_ids.CheckError, match="exactly one '## 10.' section.*has 0"):
        td_test_ids.plan_slices(f"{fence}\n" + ADR)


def test_plan_slices_reads_only_a_real_gfm_table():
    # #254 F1 (round 2): the header needs its delimiter row, with as many cells; a 'slice'
    # data cell elsewhere starts no table; a row's indent of up to 3 spaces is allowed.
    no_delim = ADR.replace("|---|---|", "| text | x |")
    short_delim = ADR.replace("|---|---|", "|---|")
    for text in (no_delim, short_delim):
        with pytest.raises(td_test_ids.CheckError, match="exactly one slice-plan table.*has 0"):
            td_test_ids.plan_slices(text)
    terms = "| term | meaning |\n|---|---|\n| slice | a PR series |\n| step | x |\n\n"
    assert td_test_ids.plan_slices(ADR.replace("| slice |", terms + "| slice |")) == {"S0a", "S1"}
    indented = ADR.replace("| **S0a**", "  | **S0a**")
    assert td_test_ids.plan_slices(indented) == {"S0a", "S1"}
    code = ADR.replace("| **S0a**", "    | **S0a**")  # 4 spaces: not a table row
    assert td_test_ids.plan_slices(code) == set()


def test_plan_slices_stops_at_any_level_1_or_2_heading():
    # #254 F2 (round 2): an H1 between §10 and the plan ends §10.
    with pytest.raises(td_test_ids.CheckError, match="exactly one slice-plan table.*has 0"):
        td_test_ids.plan_slices(ADR.replace("| slice |", "# Archive\n\n| slice |"))
    # A level-3 heading and a thematic break after a blank line don't.
    other = "### 10.1 Detail\n\nx\n\n---\n\n"
    assert td_test_ids.plan_slices(ADR.replace("| slice |", other + "| slice |")) == {"S0a", "S1"}


@pytest.mark.parametrize(
    "above, under",
    [("Archive", "======="), ("#254 Appendix", "---"), ("- a note", "---"), ("| x |", "-")],
)
def test_plan_slices_refuses_setext_underlines(above, under):
    # Readers may see a setext heading, or a break: the gate refuses to guess (#254).
    text = ADR.replace("| slice |", f"{above}\n{under}\n\n| slice |")
    with pytest.raises(td_test_ids.CheckError, match="a setext heading"):
        td_test_ids.plan_slices(text)


def test_plan_slices_ignores_comments_and_refuses_nested_fences():
    # #254 F3 (round 2): a commented-out plan doesn't count; a one-line comment hides
    # nothing after it; a fence that doesn't start at column 0, other HTML, or a mid-line
    # comment fails closed.
    table = ADR[ADR.index("| slice") : ADR.index("\n\n## App")]
    commented = ADR.replace(table, "<!--\n" + table + "\n-->")
    with pytest.raises(td_test_ids.CheckError, match="has 0"):
        td_test_ids.plan_slices(commented)
    with pytest.raises(td_test_ids.CheckError, match="exactly one '## 10.' section.*has 0"):
        td_test_ids.plan_slices("<!-- open to the end\n" + ADR)
    for note in ("<!-- a note --> x", "<!-->", "<!--->"):
        text = ADR.replace("| slice |", note + "\n\n| slice |")
        assert td_test_ids.plan_slices(text) == {"S0a", "S1"}
    nested = ("- ```\n", "1. ~~~\n", "    ```\n", "\t```\n", "- step\n\n  ~~~\n")
    for bad in nested:
        with pytest.raises(td_test_ids.CheckError, match=r"ADR-001:\d+: a fence must start"):
            td_test_ids.plan_slices("# ADR\n\n" + bad + ADR)
    for bad in ("text <!-- x -->\n", "<pre>\n", "<details>\n", "</div>\n", "<?x\n"):
        with pytest.raises(td_test_ids.CheckError, match="ADR-001:3: the only HTML"):
            td_test_ids.plan_slices("# ADR\n\n" + bad + ADR)


def test_plan_slices_reads_a_slice_data_row_as_data():
    # #254 F1 (round 2): a 'slice' data row followed by a delimiter-shaped row is not a
    # second plan header.
    terms = "| term | meaning |\n|---|---|\n| slice | x |\n|---|---|\n\n"
    assert td_test_ids.plan_slices(ADR.replace("| slice |", terms + "| slice |")) == {"S0a", "S1"}


def test_plan_slices_splits_lines_as_commonmark_does():
    # U+2028 and friends don't end a line, so this '## 10.' is paragraph text; CR does.
    fake = "note\u2028## 10. Plan\u2028| slice | x |\u2028|---|---|\u2028| **S99** | x |\n\n"
    assert td_test_ids.plan_slices(fake + ADR) == {"S0a", "S1"}
    assert td_test_ids.plan_slices(ADR.replace("\n", "\r\n")) == {"S0a", "S1"}
    assert td_test_ids.plan_slices(ADR.replace("\n", "\r")) == {"S0a", "S1"}


def test_plan_slices_counts_cells_as_gfm_does():
    # Self-review (#254): an extra edge pipe or an escaped pipe changes GFM's cell count, so
    # these headers don't match their delimiter rows and GFM renders no table.
    for header in ("|| slice | files |", "| slice | files ||", "| slice | a \\| b |"):
        text = ADR.replace("| slice | files |", header)
        if "\\|" in header:
            text = text.replace("|---|---|", "|---|---|---|")
        with pytest.raises(td_test_ids.CheckError, match="has 0"):
            td_test_ids.plan_slices(text)


def test_plan_slices_needs_a_blank_line_around_the_plan():
    # Self-review (#254): GFM carries a table on through a pipe-less row, so a header right
    # after another table's row is that table's data, and a pipe-less line after the plan
    # is still one of its rows.
    lazy = "| term | m |\n|---|---|\na | b\n"
    with pytest.raises(td_test_ids.CheckError, match="has 0"):
        td_test_ids.plan_slices(ADR.replace("| slice |", lazy + "| slice |"))
    with pytest.raises(td_test_ids.CheckError, match="the slice plan must end at a blank line"):
        td_test_ids.plan_slices(
            ADR.replace("| **S1** Gate | `node/` |\n", "| **S1** x |\n**S2** | x\n")
        )


@pytest.mark.parametrize("prefix", ["1. old:\n\n    ", "> ", "- "])
def test_plan_slices_refuses_a_plan_table_in_a_container(prefix):
    # Self-review (#254): a second '| slice |' table in a list or quote is still a table.
    table = ADR[ADR.index("| slice") : ADR.index("\n\n## App")]
    text = ADR.replace("\n\n## App", "\n\n" + prefix + table.split("\n")[0] + "\n\n## App")
    with pytest.raises(td_test_ids.CheckError, match="a '\\| slice \\|' table in a list"):
        td_test_ids.plan_slices(text)


def test_plan_slices_needs_one_section_10_and_atx_levels():
    # Self-review (#254): two '## 10.' headings fail; '#254 x' is no heading, and an indented
    # '  ## 11.' is one.
    with pytest.raises(td_test_ids.CheckError, match="exactly one '## 10.' section.*has 2"):
        td_test_ids.plan_slices(ADR + "\n## 10. Again\n")
    note = ADR.replace("| slice |", "#254 note\n\n| slice |")
    assert td_test_ids.plan_slices(note) == {"S0a", "S1"}
    with pytest.raises(td_test_ids.CheckError, match="has 0"):
        td_test_ids.plan_slices(ADR.replace("| slice |", "  ## 11. Next\n\n| slice |"))


# --- JUnit --------------------------------------------------------------------------------


def test_junit_results_only_passing_cases_discharge(tmp_path):
    f = tmp_path / "j.xml"
    f.write_text(
        junit(
            [
                ("ok", ["C1", "C2"], None),
                ("skip", ["C3"], "skipped"),
                ("fail", ["C4"], "failure"),
                ("err", ["C5"], "error"),
                ("untagged", [], None),
            ]
        )
    )
    passed, other, count = td_test_ids.junit_results(f)
    assert set(passed) == {"C1", "C2"} and set(other) == {"C3", "C4", "C5"} and count == 5


@pytest.mark.parametrize(
    "content, message",
    [
        (None, "FileNotFoundError"),
        ("", "ParseError"),
        ("<testsuites><testsuite>", "ParseError"),
        ("<html/>", "unexpected root"),
        ("<testsuites><testsuite/></testsuites>", "no test cases"),
    ],
)
def test_junit_missing_empty_or_malformed_fails(tmp_path, content, message):
    f = tmp_path / "j.xml"
    if content is not None:
        f.write_text(content)
    with pytest.raises(td_test_ids.CheckError, match=message):
        td_test_ids.junit_results(f)


# --- the whole check ----------------------------------------------------------------------


def run(tmp_path, monkeypatch, capsys, cases, event="push", **env) -> tuple[int, str]:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "j.xml").write_text(junit(cases))
    monkeypatch.setenv("EVENT", event)
    for k in ("BASE_SHA", "PR_BODY_FILE", "NEEDS"):
        monkeypatch.delenv(k, raising=False)
    if "PR_BODY" in env:  # the workflow hands the body over as a file (#254 F23-B)
        (tmp_path / "body.txt").write_text(env.pop("PR_BODY"), encoding="utf-8")
        env["PR_BODY_FILE"] = str(tmp_path / "body.txt")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    code = td_test_ids.main(["--junit", "j.xml"])
    return code, capsys.readouterr().out


def test_enforced_td_needs_every_id_passing(tmp_path, monkeypatch, capsys):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1", "C2"], "yes")})
    code, out = run(tmp_path, monkeypatch, capsys, [("a", ["C1"], None), ("b", ["C2"], None)])
    assert code == 0 and "every check passed" in out
    code, out = run(tmp_path, monkeypatch, capsys, [("a", ["C1"], None), ("b", ["C2"], "skipped")])
    assert code == 1 and "C2 (TD-slice-1) has no passing test (did not pass: t::b)" in out
    code, out = run(tmp_path, monkeypatch, capsys, [("a", ["C1"], None)])
    assert code == 1 and "C2 (TD-slice-1) has no passing test" in out


def test_unenforced_td_prints_a_notice(tmp_path, monkeypatch, capsys):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1", "C2"], "no")})
    code, out = run(tmp_path, monkeypatch, capsys, [("a", ["C1"], None)])
    assert code == 0
    assert "TD-slice-1 (S1) is 'Enforced: no': 2 IDs, 1 discharged" in out
    assert "missing IDs fail only once the TD says 'Enforced: yes'" in out
    assert "run on pull requests only" in out


def test_unknown_id_fails_even_when_not_enforced(tmp_path, monkeypatch, capsys):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"], "no")})
    code, out = run(tmp_path, monkeypatch, capsys, [("a", ["Z9"], "skipped")])
    assert code == 1 and "Z9 is named by a test but listed in no TD (t::a)" in out


def test_bad_event_or_base_fails(tmp_path, monkeypatch, capsys):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"])})
    assert run(tmp_path, monkeypatch, capsys, [("a", [], None)], event="")[0] == 1
    code, out = run(
        tmp_path, monkeypatch, capsys, [("a", [], None)], "pull_request", BASE_SHA="main"
    )
    assert code == 1 and "BASE_SHA must be" in out


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def base_repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1", "C2"], "yes")})
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path, git(tmp_path, "rev-parse", "HEAD")


PASSING = [("a", ["C1"], None), ("b", ["C2"], None)]


@needs_git
@pytest.mark.parametrize(
    "body, code",
    [
        ("", 1),
        ("TD-ID-REMOVED: C2", 1),  # no reason
        ("TD-ID-REMOVED: C2 - merged into C1", 0),
        ("TD-ID-REMOVED: C2 — merged into C1", 0),
        ("intro\n  TD-ID-REMOVED: C2 - merged into C1  \nmore", 0),
        ("TD-ID-REMOVED: C3 - wrong id", 1),
    ],
)
def test_removed_id_needs_a_waiver(base_repo, monkeypatch, capsys, body, code):
    repo, base = base_repo
    write_docs(repo, {"TD-slice-1.md": td_text(["C1"], "yes")})
    got, out = run(
        repo, monkeypatch, capsys, PASSING[:1], "pull_request", BASE_SHA=base, PR_BODY=body
    )
    assert got == code
    if code:
        assert "C2 (TD-slice-1) was removed" in out


@needs_git
@pytest.mark.parametrize(
    "body, code",
    [
        ("", 1),
        ("TD-ENFORCEMENT-OFF: TD-slice-1 - S1 reverted", 0),
        ("TD-ENFORCEMENT-OFF: TD-slice-2 - wrong TD", 1),
    ],
)
def test_turning_enforcement_off_needs_a_waiver(base_repo, monkeypatch, capsys, body, code):
    repo, base = base_repo
    write_docs(repo, {"TD-slice-1.md": td_text(["C1", "C2"], "no")})
    got, out = run(repo, monkeypatch, capsys, PASSING, "pull_request", BASE_SHA=base, PR_BODY=body)
    assert got == code
    if code:
        assert "TD-slice-1 was 'Enforced: yes' on the base" in out


@needs_git
def test_deleting_an_enforced_td_needs_both_waivers(base_repo, monkeypatch, capsys):
    repo, base = base_repo
    write_docs(repo, {})
    code, out = run(repo, monkeypatch, capsys, [("a", [], None)], "pull_request", BASE_SHA=base)
    assert code == 1
    assert "C1 (TD-slice-1) was removed" in out and "was 'Enforced: yes'" in out
    body = (
        "TD-ID-REMOVED: C1 - gone\nTD-ID-REMOVED: C2 - gone\nTD-ENFORCEMENT-OFF: TD-slice-1 - gone"
    )
    code, _ = run(
        repo, monkeypatch, capsys, [("a", [], None)], "pull_request", BASE_SHA=base, PR_BODY=body
    )
    assert code == 0


@needs_git
def test_push_skips_the_removal_checks(base_repo, monkeypatch, capsys):
    repo, _ = base_repo
    write_docs(repo, {"TD-slice-1.md": td_text(["C1"], "no")})
    code, out = run(repo, monkeypatch, capsys, PASSING[:1], "push")
    assert code == 0 and "run on pull requests only" in out


@needs_git
def test_base_td_without_flag_is_not_ratcheted(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q", "-b", "main")
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"], None)})
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "before the check existed")
    base = git(tmp_path, "rev-parse", "HEAD")
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"], "no")})
    code, _ = run(
        tmp_path, monkeypatch, capsys, [("a", ["C1"], None)], "pull_request", BASE_SHA=base
    )
    assert code == 0


@needs_git
@pytest.mark.parametrize(
    "cases, body, code",
    [
        (PASSING[:1], "", 1),
        ([("a", ["C1"], None), ("b", ["C2"], "skipped")], "", 1),
        (PASSING, "", 1),  # passing now, but a later PR could drop the test unseen
        (PASSING[:1], "TD-ID-REMOVED: C2 - now a PPE-only check", 0),
    ],
)
def test_moving_an_enforced_id_out_of_enforcement_needs_a_waiver(
    base_repo, monkeypatch, capsys, cases, body, code
):
    # #254 F36-A: C2 moves from enforced TD-slice-1 to TD-slice-0a at 'Enforced: no'.
    repo, base = base_repo
    tds = {"TD-slice-1.md": td_text(["C1"], "yes"), "TD-slice-0a.md": td_text(["C2"], "no")}
    write_docs(repo, tds)
    got, out = run(repo, monkeypatch, capsys, cases, "pull_request", BASE_SHA=base, PR_BODY=body)
    assert got == code
    if code:
        assert "C2 moved from TD-slice-1 ('Enforced: yes' on the base) to TD-slice-0a" in out


@needs_git
def test_a_long_multibyte_body_is_read_whole(base_repo, monkeypatch, capsys):
    # #254 F23-B: 135,000 bytes, over Linux's 131,072-byte limit on one environment string.
    repo, base = base_repo
    write_docs(repo, {"TD-slice-1.md": td_text(["C1"], "yes")})
    body = "€" * 45000 + "\nTD-ID-REMOVED: C2 - merged into C1\n"
    got, _ = run(repo, monkeypatch, capsys, PASSING[:1], "pull_request", BASE_SHA=base,
                 PR_BODY=body)  # fmt: skip
    assert got == 0


@needs_git
def test_an_unreadable_body_file_fails(base_repo, monkeypatch, capsys):
    repo, base = base_repo
    missing = str(repo / "no-such-body.txt")
    got, out = run(repo, monkeypatch, capsys, PASSING, "pull_request", BASE_SHA=base,
                   PR_BODY_FILE=missing)  # fmt: skip
    assert got == 1 and "PR_BODY_FILE" in out and "FileNotFoundError" in out


@needs_git
@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="the step is bash")
def test_the_workflow_step_hands_a_long_body_to_the_checker(base_repo):
    # #254 F23-B: run ci.yml's own step script, as the ubuntu runner does. The overflow is
    # Linux's (131,072 bytes per environment string), so the ubuntu leg is the one that bites.
    import yaml

    repo, base = base_repo
    write_docs(repo, {"TD-slice-1.md": td_text(["C1"], "yes")})
    (repo / "tools" / "ci").mkdir(parents=True)
    shutil.copy(ROOT / "tools" / "ci" / "td_test_ids.py", repo / "tools" / "ci")
    temp = repo / "runner-temp"
    for sub, name in (("junit", "junit.xml"), ("junit-ppe", "junit-ppe.xml")):
        (temp / sub).mkdir(parents=True)
        (temp / sub / name).write_text(junit(PASSING[:1]))
    body = "€" * 45000 + "\nTD-ID-REMOVED: C2 - merged into C1\n"
    (temp / "pr-body.txt").write_text(body, encoding="utf-8")
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "td-test-ids"
    ]["steps"]
    script = next(s["run"] for s in steps if s.get("name", "").startswith("Every TD test ID"))
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(temp), "EVENT": "pull_request",
           "BASE_SHA": base}  # fmt: skip
    r = subprocess.run(["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True,
                       text=True, check=False)  # fmt: skip
    assert r.returncode == 0, r.stdout + r.stderr
    assert "every check passed" in r.stdout


# --- the td marker hook -------------------------------------------------------------------


def item(*marks):
    return SimpleNamespace(
        nodeid="t::x",
        user_properties=[],
        iter_markers=lambda name: [m.mark for m in marks if m.mark.name == name],
    )


def test_td_marker_records_properties():
    it = item(pytest.mark.td("C1", "K-OAS1"), pytest.mark.td("C1"), pytest.mark.skip)
    hooks.pytest_collection_modifyitems([it])
    assert it.user_properties == [("td", "C1"), ("td", "K-OAS1")]


@pytest.mark.parametrize(
    "mark", [pytest.mark.td(), pytest.mark.td("c1"), pytest.mark.td(1), pytest.mark.td(id="C1")]
)
def test_td_marker_misuse_is_an_error(mark):
    with pytest.raises(pytest.UsageError):
        hooks.td_ids(item(mark))


# --- two reports, and failing closed on the jobs it reads (#9, S0b) ------------------------

OK_NEEDS = '{"test": {"result": "success", "outputs": {}}, "ppe": {"result": "success"}}'


def two_reports(tmp_path, test_cases, ppe_cases) -> list[str]:
    (tmp_path / "test.xml").write_text(junit(test_cases))
    if ppe_cases is not None:
        (tmp_path / "ppe.xml").write_text(
            ppe_cases if isinstance(ppe_cases, str) else junit(ppe_cases)
        )
    return ["--junit", "test.xml", "--junit", "ppe.xml"]


def test_ids_are_discharged_from_both_reports(tmp_path, monkeypatch, capsys):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1", "P1"], "yes")})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVENT", "push")
    monkeypatch.setenv("NEEDS", OK_NEEDS)
    args = two_reports(tmp_path, [("unit", ["C1"], None)], [("behaviour", ["P1"], None)])
    assert td_test_ids.main(args) == 0
    assert "2 test cases read from 2 JUnit file(s)" in capsys.readouterr().out
    # Without the ppe report, P1 is not discharged.
    assert td_test_ids.main(["--junit", "test.xml"]) == 1
    assert "P1 (TD-slice-1) has no passing test" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("ppe_report", "message"),
    [
        (None, "JUnit file ppe.xml: FileNotFoundError"),
        ("", "JUnit file ppe.xml: ParseError"),
        ("<testsuites><testsuite/></testsuites>", "JUnit file ppe.xml: no test cases"),
        ("<html/>", "unexpected root element <html>"),
    ],
)
def test_a_missing_empty_or_malformed_ppe_report_fails_even_unenforced(
    tmp_path, monkeypatch, capsys, ppe_report, message
):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"], "no")})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVENT", "push")
    monkeypatch.setenv("NEEDS", OK_NEEDS)
    assert td_test_ids.main(two_reports(tmp_path, [("unit", ["C1"], None)], ppe_report)) == 1
    assert message in capsys.readouterr().out


@pytest.mark.parametrize("result", ["failure", "skipped", "cancelled"])
def test_a_ppe_job_that_did_not_succeed_fails_closed(tmp_path, monkeypatch, capsys, result):
    write_docs(tmp_path, {"TD-slice-1.md": td_text(["C1"], "no")})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EVENT", "push")
    monkeypatch.setenv(
        "NEEDS",
        OK_NEEDS.replace('"ppe": {"result": "success"}', f'"ppe": {{"result": "{result}"}}'),
    )
    expected = f"job ppe did not succeed ({result})"
    assert td_test_ids.main(["--check-needs"]) == 1
    assert expected in capsys.readouterr().out
    args = two_reports(tmp_path, [("unit", ["C1"], None)], [("behaviour", [], None)])
    assert td_test_ids.main(args) == 1
    assert expected in capsys.readouterr().out


def test_check_needs_passes_when_every_job_succeeded(monkeypatch, capsys):
    monkeypatch.setenv("NEEDS", OK_NEEDS)
    assert td_test_ids.main(["--check-needs"]) == 0
    assert "every job it reads succeeded" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("not json", "NEEDS is not the workflow's needs context"),
        ("{}", "NEEDS lists no jobs"),
        ('{"ppe": "success"}', "NEEDS is not"),
        ("[]", "NEEDS is not"),
    ],
)
def test_malformed_needs_fails(monkeypatch, capsys, raw, message):
    monkeypatch.setenv("NEEDS", raw)
    assert td_test_ids.main(["--check-needs"]) == 1
    assert message in capsys.readouterr().out


def test_no_junit_file_is_a_usage_error(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("NEEDS", raising=False)
    assert td_test_ids.main([]) == 1
    assert "give at least one --junit file" in capsys.readouterr().out
