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

MARK = "<!-- slice-plan -->"
ADR = (
    "# ADR\n\n## 9. Evaluation\n\nx\n\n## 10. Slice plan\n\nRules.\n\n"
    f"{MARK}\n\n| slice | files |\n|---|---|\n"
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
    with pytest.raises(td_test_ids.CheckError, match="exactly one '10.' heading.*has 0"):
        td_test_ids.load_tds(design, adr)


def above(text: str) -> str:
    """ADR with `text` just above the plan's marker line."""
    return ADR.replace(MARK, text + MARK)


TABLE = ADR[ADR.index("| slice") : ADR.index("\n\n## App")]
BAD_PLAN = "needs a blank line, then the '| slice |' header"


def test_plan_slices_reads_only_the_marked_table():
    # #254 F1: another table in §10, a 'slice' table or a 'slice' data row elsewhere supply
    # no slices; the marker must be there once, outside code and comments, and in §10.
    deps = "| slice | x |\n|---|---|\n| **S99** Dependency row | x |\n| slice | y |\n\n"
    after = ADR.replace("\n\n## App", "\n\n" + deps + "## App")
    for text in (above(deps), after, ADR.replace("| slice |", "| Slice |")):
        assert td_test_ids.plan_slices(text) == {"S0a", "S1"}
    one = "exactly one '<!-- slice-plan -->' line"
    for text in (
        ADR.replace(MARK, "<!-- plan -->"),
        ADR + f"\n{MARK}\n",
        ADR + f"\n```\n{MARK}\n```\n",
        ADR + f"\n<!--\n{MARK}\n-->\n",
        ADR.replace(MARK, "  " + MARK),
    ):
        with pytest.raises(td_test_ids.CheckError, match=one):
            td_test_ids.plan_slices(text)
    early = ADR.replace(MARK + "\n\n" + TABLE, "").replace("## 10.", f"{MARK}\n\n{TABLE}\n\n## 10.")
    # #254 F4: an H1 or H2 in a list item or a quote ends §10 just as a top-level one does.
    for text in (
        early,
        above("# Archive\n\n"),
        above("- note\n\n  ## Aside\n\n"),
        above("> ## Aside\n\n"),
        above("> - # Aside\n\n"),
    ):
        with pytest.raises(td_test_ids.CheckError, match="must be in §10"):
            td_test_ids.plan_slices(text)
    # A level-3 heading, a '#254' line and a break don't end §10 (#254 F6: '---' under a
    # heading is a break).
    other = "## 10. Slice plan\n---\n\n### Detail\n\n> ### Quoted\n\n#254 note\n\n---\n\n"
    text = ADR.replace("## 10. Slice plan\n\n", other)
    assert td_test_ids.plan_slices(text) == {"S0a", "S1"}


def test_plan_slices_needs_one_section_10_heading():
    # #254 F2: any heading reading '10.' counts, at any level or indent; it must be '## 10. '.
    for extra in (
        "## 10. Again",
        "  ## 10. Again",
        "##\t10. Again",
        "### 10. Note",
        "- ## 10. In a list",
        "> ## 10. In a quote",
    ):
        with pytest.raises(td_test_ids.CheckError, match="exactly one '10.' heading.*has 2"):
            td_test_ids.plan_slices(ADR + f"\n{extra}\n")
    with pytest.raises(td_test_ids.CheckError, match="spelled '## 10. ' \\(has 1"):
        td_test_ids.plan_slices(ADR.replace("## 10.", " ## 10."))
    # #254 round 5 F4: a '10.1' subsection is another section; '10.' at the line's end isn't.
    sub = ADR.replace("Rules.\n\n", "Rules.\n\n### 10.1 Details\n\n- ### 10.2 More\n\n")
    assert td_test_ids.plan_slices(sub) == {"S0a", "S1"}
    with pytest.raises(td_test_ids.CheckError, match="exactly one '10.' heading.*has 2"):
        td_test_ids.plan_slices(ADR + "\n### 10.\n")


def test_plan_slices_reads_a_gfm_table_after_a_blank_line():
    # #254 F1, F3: a blank line (tabs allowed) after the marker, the header, a delimiter row
    # with as many cells (any GFM delimiter), then a blank line or the end.
    tabs = ADR.replace(f"{MARK}\n\n", f"{MARK}\n\t\n").replace("|\n\n## App", "|\n \t\n## App")
    short = ADR.replace("|---|---|", "|:-:|-:|")
    padded = ADR.replace("|---|---|", "| \t--- | ---\t|")
    # #254 F3: GitHub renders the ID the same with any spaces or tabs after the pipe.
    snug = ADR.replace("| **S0a**", "|**S0a**").replace("| **S1**", "|  \t**S1**")
    for text in (tabs, short, padded, snug, ADR[: ADR.index("\n\n## App") + 1]):
        assert td_test_ids.plan_slices(text) == {"S0a", "S1"}
    # A cell that holds the ID after other text is no row; '||' is a row with no ID.
    empty_row = ADR.replace("| **S1** Gate", "||\n| **S1** Gate")
    assert td_test_ids.plan_slices(empty_row) == {"S0a", "S1"}
    # #254 round 5: a one-line comment may stand for the blank after the marker.
    assert td_test_ids.plan_slices(ADR.replace(f"{MARK}\n\n", f"{MARK}\n<!-- x -->\n")) == {
        "S0a",
        "S1",
    }
    assert td_test_ids.plan_slices(ADR.replace("| **S1** Gate |", "| x **S1** |")) == {"S0a"}
    for text in (
        ADR.replace(f"{MARK}\n\n", f"{MARK}\n"),
        ADR.replace("|---|---|", "| text | x |"),
        ADR.replace("|---|---|", "|---|"),
        ADR.replace("|---|---|", "|---|-x-|"),
        # #254 F2: GitHub renders a paragraph when a delimiter cell holds U+00A0.
        ADR.replace("|---|---|", "|---\u00a0|---|"),
        ADR.replace("|---|---|", "|\u00a0---|---|"),
        ADR.replace("| slice |", "  | slice |"),
        ADR.replace("|---|", "  |---|"),
        ADR.replace(TABLE, "| term | x |\n|---|---|"),
        # #254 round 5 F2: a fence or a longer comment isn't the blank line.
        ADR.replace(f"{MARK}\n\n", f"{MARK}\n```\nx\n```\n"),
        ADR.replace(f"{MARK}\n\n", f"{MARK}\n<!--\nx -->\n"),
        ADR[: ADR.index(MARK) + len(MARK)],
    ):
        with pytest.raises(td_test_ids.CheckError, match=BAD_PLAN):
            td_test_ids.plan_slices(text)
    for text in (
        ADR.replace("|\n\n## App", "|\n## App"),
        ADR.replace("| **S1** Gate | `node/` |\n", "| **S1** x |\n**S2** | x\n"),
        ADR.replace("| **S1**", "  | **S1**"),
        # #254 round 5 F1: GitHub ends the table at a lone '|'; the later line is a paragraph.
        ADR.replace("| **S1** Gate", "|\n| **S1** Gate"),
        ADR.replace("| **S1** Gate", " \t|\t\n| **S1** Gate"),
        ADR.replace("| **S1** Gate", "|\t\n| **S1** Gate"),
        ADR.replace("| **S1** Gate", "|\v\n| **S1** Gate"),
        ADR.replace("| **S1** Gate", "| \f\n| **S1** Gate"),
        # #254 round 5 F2: a fence or a comment straight after the rows isn't a blank line.
        ADR.replace("|\n\n## App", "|\n```\nx\n```\n\n## App"),
        ADR.replace("|\n\n## App", "|\n<!--\nx\n-->\n\n## App"),
        ADR.replace("|\n\n## App", "|\n<!-- x -->\n\n## App"),
    ):
        with pytest.raises(td_test_ids.CheckError, match="the slice plan must end at a blank"):
            td_test_ids.plan_slices(text)


def test_plan_slices_counts_cells_as_gfm_does():
    # Self-review (#254): an extra edge pipe or an escaped pipe changes GFM's cell count.
    for header in ("|| slice | files |", "| slice | files ||", "| slice | a \\| b |"):
        text = ADR.replace("| slice | files |", header)
        if "\\|" in header:
            text = text.replace("|---|---|", "|---|---|---|")
        with pytest.raises(td_test_ids.CheckError, match=BAD_PLAN):
            td_test_ids.plan_slices(text)


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_plan_slices_ignores_headings_in_fences(fence):
    # #254 F2: a fenced '## 10.' or '# ' doesn't count; nor do fenced slice rows.
    early = f"{fence}md\n## 10. Example\n{MARK}\n| **S99** x |\n{fence}\n\n".replace(MARK, "x")
    other = {"```": "~~~", "~~~": "```", "````": "```"}[fence]
    # A shorter, other-character or info-string fence doesn't close the open block, and an
    # inline ```code``` line opens none.
    inside = f"{fence}\n{other}\n{fence}py\n# Example\n| **S98** x |\n{fence}\n\n```x``` y\n\n"
    text = ADR.replace("## 9.", early + "## 9.")
    assert td_test_ids.plan_slices(above(inside)) == td_test_ids.plan_slices(text) == {"S0a", "S1"}
    with pytest.raises(td_test_ids.CheckError, match="exactly one '10.' heading.*has 0"):
        td_test_ids.plan_slices(f"{fence}\n" + ADR)
    # Self-review (#254): only spaces and tabs may follow a closing fence; after a
    # no-break space the fence stays open to the end, hiding the marker.
    fake = ADR.replace(MARK, f"{fence}text\n{fence}\u00a0\n{MARK}")
    with pytest.raises(td_test_ids.CheckError, match="exactly one '<!-- slice-plan"):
        td_test_ids.plan_slices(fake)


@pytest.mark.parametrize(
    "over, under",
    [
        ("Archive", "======="),
        ("#254 Appendix", "---"),
        ("- a note", "---"),
        ("| x |", "-"),
        # Self-review (#254 F4): an underline in a quote or list item is refused the same way.
        ("> Aside", "> ---"),
        ("> Aside", "> ==="),
        ("- a\n\n  - Aside", "    ---"),
    ],
)
def test_plan_slices_refuses_setext_underlines(over, under):
    # Readers may see a setext heading, or a break: the gate refuses to guess (#254 F6).
    with pytest.raises(td_test_ids.CheckError, match="straight under text"):
        td_test_ids.plan_slices(above(f"{over}\n{under}\n\n"))


def test_plan_slices_reads_comments_strictly():
    # #254 F3, F4: a commented-out plan doesn't count and a comment open to the end hides
    # the rest; one-line comments hide nothing; a second '<!--' after a '-->' fails.
    with pytest.raises(td_test_ids.CheckError, match="exactly one '<!-- slice-plan"):
        td_test_ids.plan_slices(
            ADR.replace(MARK, "<!--\n" + MARK).replace("|\n\n## App", "|\n-->\n\n## App")
        )
    with pytest.raises(td_test_ids.CheckError, match="exactly one '10.' heading.*has 0"):
        td_test_ids.plan_slices("<!-- open to the end\n" + ADR)
    for note in ("<!-- a note --> x", "<!-->", "<!--->", "<!--\nmore\n--> x"):
        assert td_test_ids.plan_slices(above(note + "\n\n")) == {"S0a", "S1"}
    for note in ("<!-- a --> <!-- b\n\n-->", "<!--\na\n--> <!-- b\n-->", "<!-- a --> <details>"):
        with pytest.raises(td_test_ids.CheckError, match="a '<' after a comment's '-->'"):
            td_test_ids.plan_slices("# ADR\n\n" + note + "\n\n" + ADR)


def test_plan_slices_refuses_nested_fences_and_other_html():
    # #254 F3, F7, F8: a fence not at column 0 (indented, in a list item or in a quote),
    # HTML other than a comment block, an autolink, or '<!--' mid-line fails closed.
    nested = (
        "- ```\n",
        "1. ~~~\n",
        "    ```\n",
        "\t```\n",
        "- step\n\n  ~~~\n",
        "> ```\n",
        ">~~~\n",
    )
    for bad in nested:
        with pytest.raises(td_test_ids.CheckError, match=r"ADR-001:\d+: a fence must start"):
            td_test_ids.plan_slices("# ADR\n\n" + bad + ADR)
    # #254 round 5 F3: GitHub renders these as inline code in a list, quote or paragraph.
    for code in ("- ```x``` y\n", "> ```x``` y\n", "  ```x``` y\n", "1. ```` a`b ````\n"):
        assert td_test_ids.plan_slices("# ADR\n\n" + code + "\n" + ADR) == {"S0a", "S1"}
    html = ("text <!-- x -->", "<pre>", "<details>", "</div>", "<?x", "<https://x.test>")
    html += ("> <h2>Aside</h2>", "- <h1>Aside</h1>")  # self-review (#254 F4): in containers
    for bad in html + ("    <!-- example -->",):
        with pytest.raises(td_test_ids.CheckError, match="ADR-001:3: an HTML tag or autolink"):
            td_test_ids.plan_slices("# ADR\n\n" + bad + "\n" + ADR)


def test_plan_slices_reads_deep_indents_without_a_fence_quickly(tmp_path):
    # #254 F1: the nested-fence check let '+' re-split an indent it had matched, so indented
    # text with no fence took exponential time. Run in a child, which a hang can't stall.
    indent = " \t" * 20
    deep = "".join(f"{p}{indent}text\n\n" for p in ("", "> ", "- ", "1. "))
    adr = tmp_path / "adr.md"
    adr.write_text(above(deep), encoding="utf-8")
    script = (
        "import importlib.util, pathlib, sys\n"
        "s = importlib.util.spec_from_file_location('t', sys.argv[1])\n"
        "m = importlib.util.module_from_spec(s); sys.modules['t'] = m; s.loader.exec_module(m)\n"
        "print(sorted(m.plan_slices(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'))))\n"
    )
    checker = str(ROOT / "tools" / "ci" / "td_test_ids.py")
    cmd = [sys.executable, "-c", script, checker, str(adr)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert (r.returncode, r.stdout.strip()) == (0, "['S0a', 'S1']"), r.stderr


def test_plan_slices_splits_lines_as_commonmark_does():
    # U+2028 and friends don't end a line, so this '## 10.' is paragraph text; CR does.
    fake = "note\u2028## 10. Plan\u2028| slice | x |\u2028|---|---|\u2028| **S99** | x |\n\n"
    assert td_test_ids.plan_slices(fake + ADR) == {"S0a", "S1"}
    assert td_test_ids.plan_slices(ADR.replace("\n", "\r\n")) == {"S0a", "S1"}
    assert td_test_ids.plan_slices(ADR.replace("\n", "\r")) == {"S0a", "S1"}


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
    got, _ = run(
        repo, monkeypatch, capsys, PASSING[:1], "pull_request", BASE_SHA=base, PR_BODY=body
    )
    assert got == 0


@needs_git
def test_an_unreadable_body_file_fails(base_repo, monkeypatch, capsys):
    repo, base = base_repo
    missing = str(repo / "no-such-body.txt")
    got, out = run(
        repo, monkeypatch, capsys, PASSING, "pull_request", BASE_SHA=base, PR_BODY_FILE=missing
    )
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
    for name in ("junit.xml", "junit-ppe.xml", "junit-pester.xml", "junit-bats.xml"):
        sub = name.removesuffix(".xml")
        (temp / sub).mkdir(parents=True)
        (temp / sub / name).write_text(junit(PASSING[:1]))
    body = "€" * 45000 + "\nTD-ID-REMOVED: C2 - merged into C1\n"
    (temp / "pr-body.txt").write_text(body, encoding="utf-8")
    steps = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"][
        "td-test-ids"
    ]["steps"]
    script = next(s["run"] for s in steps if s.get("name", "").startswith("Every TD test ID"))
    env = {
        "PATH": os.environ["PATH"],
        "RUNNER_TEMP": str(temp),
        "EVENT": "pull_request",
        "BASE_SHA": base,
    }
    r = subprocess.run(
        ["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "every check passed" in r.stdout
    # The step reads the Pester report too: without it, it fails (PT1).
    (temp / "junit-pester" / "junit-pester.xml").unlink()
    r = subprocess.run(
        ["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True, text=True, check=False
    )
    assert r.returncode == 1, r.stdout + r.stderr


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
