#!/usr/bin/env python3
"""TD test-ID check (SPEC REQ-60, REQ-63; issue #16). Standard library only.

    td_test_ids.py --junit <file> [--junit <file> ...]
    td_test_ids.py --check-needs

Every test scenario a slice's TD lists must be discharged by a test that ran and passed.

- **TD IDs.** Every `docs/design/TD-slice-<N>.md` is parsed strictly. Its test tables are the
  Markdown tables whose header's first cell is `id`; the first cell of every row must be an
  ID such as `C1`, `HL4` or `K-OAS1`. A table without its separator row, a row whose first
  cell isn't an ID, a TD with no test table, and an ID listed twice (in one TD or across TDs)
  all fail.
- **Enforcement.** Each TD carries exactly one line `Enforced: yes` or `Enforced: no` in its
  first 20 lines; a missing line or any other value fails. The TD's slice comes from its file
  name (`TD-slice-1.md` is S1) and must have a row in ADR-001 §10's slice-plan table (a
  row in another table, elsewhere, in a fenced block or in an HTML comment doesn't count; the
  ADR must keep to the Markdown subset REQ-63 gives, or the check fails). For an enforced TD,
  every ID needs a passing test; for one that isn't, the job prints a notice.
- **Discharge by execution.** IDs are read from every JUnit file given: in CI, the
  `test-linux` job's (`junit-test-ubuntu`), the `ppe` job's (`junit-ppe`), the macOS `test`
  leg's bats report (`junit-bats`, IDs added by `bats_td.py`) and the Windows
  `test` leg's Pester report (`junit-pester`), from the same run. Python tests declare IDs with
  `@pytest.mark.td("H14")`, recorded as `td` properties by `tests/conftest.py`; a Pester test
  starts its `It` name with `[WC1]`, recorded the same way by `pester_td.py`. Only a test
  case with no `failure`, `error` or `skipped` element discharges its IDs, so a skipped,
  xfailed or uncollected test leaves them unresolved. A missing, empty
  or malformed JUnit file fails; it never means "nothing to check", and that holds for each
  file, so a missing `ppe` report can't shrink the set of IDs read. A test that names an ID
  absent from every TD fails.
- **Fail closed on the jobs it reads** (`--check-needs`, and again in the main check). With
  `NEEDS` set (the workflow's `toJSON(needs)`), every job it lists must have succeeded: a
  failed, cancelled or skipped `test-linux`, `test` or `ppe` fails this check, even while
  every TD says `Enforced: no`.
- **Obligations can't silently shrink** (pull requests only). Against the base commit:
  - every ID that disappears needs a PR-body line `TD-ID-REMOVED: <ID> - <reason>`;
  - so does an ID an enforced base TD listed that the PR moves into a TD at 'Enforced: no',
    even while its test passes (a later PR could drop the test unseen);
  - a TD that main has as `Enforced: yes` and the PR turns to `no` or deletes needs a line
    `TD-ENFORCEMENT-OFF: TD-slice-<N> - <reason>`.
  The separator may be " - " or " — ". A base TD written before this check existed has no
  'Enforced:' line and counts as 'Enforced: no'. The human-proxy confirms each waiver at
  review. On a push to main both checks are skipped with a notice: main changes only by pull
  request, whose run enforced them, and a merge commit's first-parent diff would show the very
  removal the pull request waived.

Environment: EVENT (`pull_request` or `push`), BASE_SHA (pull requests), NEEDS, and
PR_BODY_FILE: the path of a file holding the PR body. The body comes as a file, not as an
environment value, because a long body exceeds Linux's per-string limit and stops the step
before Python starts (#254).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

TD_DIR = Path("docs/design")
ADR = Path("docs/adr/ADR-001-architecture.md")
TD_NAME_RE = re.compile(r"^TD-slice-(?P<slice>[0-9]+[a-z]?)\.md$")
ID_RE = re.compile(r"^[A-Z]{1,4}(?:-[A-Z]{1,6})?[0-9]{1,3}[a-z]?$")
ENFORCED_RE = re.compile(r"^Enforced:(.*)$")
ENFORCED_WITHIN = 20
SLICE_CELL_RE = re.compile(r"\*\*(S[0-9]+[a-z]?)\*\*.*")  # a plan row's first cell (#254 F3)
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")  # CommonMark: a fence, then its info string
# ADR-001's Markdown subset (#254): ATX headings, fences at column 0, comments as the only
# HTML. A setext underline, a fence in a list item, quote or indent, or other HTML fails closed.
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]|$)")
# Any indent, quote or list-item prefix, one character or marker at a time: no run of it
# can be matched two ways, so a failed match can't backtrack exponentially (#254 F1).
PREFIX = r"(?:[ \t]|>|(?:[-*+]|[0-9]{1,9}[.)])[ \t])"
# Any container (#254 F2); "10.1" is another section, not a second "10." (round 5 F4).
SECTION_10_RE = re.compile(f"^{PREFIX}*#{{1,6}}[ \\t]+10\\.(?:[ \\t]|$)")
# An H1 or H2 at any indent or in any container ends §10 for the marker (#254 F4).
H1_H2_RE = re.compile(f"^{PREFIX}*#{{1,2}}(?:[ \\t]|$)")
PREFIX_RE = re.compile(f"^{PREFIX}*")
PLAN_MARK = "<!-- slice-plan -->"
SETEXT_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
NESTED_FENCE_RE = re.compile(f"^{PREFIX}+(`{{3,}}|~{{3,}})(.*)$")
HTML_RE = re.compile(r"^<[A-Za-z/?!]")
SEPARATOR_RE = re.compile(r"^\|(\s*:?-{3,}:?\s*\|)+\s*$")
# A GFM delimiter cell: spaces and tabs only around it, not other Unicode spaces (#254 F2).
DELIMITER_RE = re.compile(r"[ \t]*:?-+:?[ \t]*")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
WAIVER_RE = re.compile(r"^(TD-ID-REMOVED|TD-ENFORCEMENT-OFF):\s*(\S+)\s+(?:-|—)\s+(\S.*)$")


class CheckError(Exception):
    """The check cannot run, or an input is malformed; the message says why."""


@dataclass
class TD:
    name: str  # "TD-slice-1"
    slice: str  # "S1"
    enforced: bool
    ids: dict[str, int] = field(default_factory=dict)  # id -> line number


def cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def parse_td(filename: str, text: str, *, require_flag: bool = True) -> TD:
    """Parse one TD strictly. Raises CheckError naming the file and line.

    require_flag=False is for the base commit only: a TD written before this check existed
    has no 'Enforced:' line, and counts as 'Enforced: no'.
    """
    m = TD_NAME_RE.fullmatch(filename)
    if not m:
        raise CheckError(f"{filename}: not a TD-slice-<N>.md name")
    lines = text.splitlines()
    flags = [(i, ENFORCED_RE.match(ln)) for i, ln in enumerate(lines, 1)]
    flags = [(i, f) for i, f in flags if f]
    if not flags and not require_flag:
        line_no, value = 0, "no"
    elif len(flags) != 1:
        raise CheckError(f"{filename}: needs exactly one 'Enforced: yes|no' line, has {len(flags)}")
    else:
        line_no, value = flags[0][0], flags[0][1].group(1).strip()
    if line_no > ENFORCED_WITHIN or value not in ("yes", "no"):
        raise CheckError(
            f"{filename}:{line_no}: 'Enforced:' must be 'yes' or 'no' within the first "
            f"{ENFORCED_WITHIN} lines"
        )
    td = TD(filename.removesuffix(".md"), f"S{m.group('slice')}", value == "yes")
    i, tables = 0, 0
    while i < len(lines):
        if lines[i].startswith("|") and cells(lines[i])[0].lower() == "id":
            tables += 1
            if i + 1 >= len(lines) or not SEPARATOR_RE.match(lines[i + 1]):
                raise CheckError(f"{filename}:{i + 1}: test table has no separator row")
            i += 2
            while i < len(lines) and lines[i].startswith("|"):
                tid = cells(lines[i])[0]
                if not ID_RE.fullmatch(tid):
                    raise CheckError(f"{filename}:{i + 1}: {tid!r} is not a test ID")
                if tid in td.ids:
                    raise CheckError(f"{filename}:{i + 1}: {tid} is listed twice")
                td.ids[tid] = i + 1
                i += 1
            continue
        i += 1
    if not td.ids:
        raise CheckError(f"{filename}: no test table (a header row starting '| id |')")
    return td


def check_unique(tds: list[TD]) -> None:
    seen: dict[str, str] = {}
    for td in tds:
        for tid in td.ids:
            if tid in seen:
                raise CheckError(f"{tid} is listed in both {seen[tid]} and {td.name}")
            seen[tid] = td.name


def top_level(line: str) -> str:
    """The line without its indent if it is a top-level block line (0-3 spaces), else ''."""
    stripped = line.lstrip(" ")
    return stripped if len(line) - len(stripped) <= 3 else ""


def gfm_cells(line: str) -> list[str]:
    """A table row's cells as GFM counts them: one edge pipe each side, '\\|' is no split.
    Cells are returned unstripped; GFM trims only spaces and tabs (#254 F2)."""
    body = line.strip(" \t")
    body = body[1:] if body.startswith("|") else body
    body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
    return re.split(r"(?<!\\)\|", body)


def still_open(rest: str, n: int) -> bool:
    """Whether a comment stays open after a line whose text from the comment on is `rest`.
    HTML after the '-->' fails: GitHub's output could hide what follows (#254 F4)."""
    if "-->" not in rest:
        return True
    if "<" in rest.split("-->", 1)[1]:
        raise CheckError(f"ADR-001:{n}: a '<' after a comment's '-->' (REQ-63)")
    return False


def blocks(text: str) -> list[str]:
    """ADR-001's lines, with fenced code blocks and HTML comment blocks blanked; the
    PLAN_MARK line is kept.

    The gate reads a strict subset of CommonMark and fails closed outside it (#254 F3):
    outside a fence, a fence that doesn't start at column 0 (indented, in a list item or in
    a quote), an HTML tag or autolink starting a line (after any indent, quote or list
    marker) other than a top-level comment, a '<!--' anywhere but the start of a line, a
    '<' after a comment's '-->', or '---' or '===' straight under a line of text, in a
    container or not, raises rather than being guessed at. A
    closing fence uses the opener's character, is at least as long and has nothing after
    it; a backtick opener's info string has no backtick, and a backtick run with a backtick
    after it is inline code, in a container or not. A comment block runs to the line
    holding '-->', or to the end of the file. Lines split at LF, CRLF or CR only, as
    CommonMark's do.
    """
    out: list[str] = []
    fence, comment = "", False
    for n, line in enumerate(physical(text), 1):
        m = FENCE_RE.match(line)
        block = top_level(line)
        if fence:
            if m and not m.group(2).strip(" \t") and m.group(1)[0] == fence[0]:
                fence = "" if len(m.group(1)) >= len(fence) else fence
            line = ""
        elif comment:
            comment, line = still_open(line, n), ""
        elif m and line[0] in "`~" and opens_fence(m):
            fence, line = m.group(1), ""
        elif (nested := NESTED_FENCE_RE.match(line)) and opens_fence(nested):
            raise CheckError(f"ADR-001:{n}: a fence must start at column 0 (REQ-63)")
        elif block.startswith("<!--"):
            comment, line = still_open(block[2:], n), line if line == PLAN_MARK else ""
        elif HTML_RE.match(inner(line)) or "<!--" in line:
            raise CheckError(
                f"ADR-001:{n}: an HTML tag or autolink, or a '<!--' other than a comment "
                "block, outside the Markdown the gate reads (REQ-63)"
            )
        elif SETEXT_RE.match(inner(line)) and out and under_text(out[-1]):
            raise CheckError(
                f"ADR-001:{n}: '---' or '===' straight under text (a setext heading or a "
                "break); put a blank line above it (REQ-63)"
            )
        out.append(line)
    return out


def physical(text: str) -> list[str]:
    """The text's lines, split at LF, CRLF or CR only, as CommonMark's are."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def opens_fence(m: re.Match[str]) -> bool:
    """Whether a fence-shaped run opens a fence: after a backtick run, a backtick makes the
    line inline code instead, in a container or not (#254 round 5 F3)."""
    return not (m.group(1)[0] == "`" and "`" in m.group(2))


def blank(line: str) -> bool:
    """Whether a line is blank as GFM reads one: spaces and tabs only."""
    return not line.strip(" \t")


def inner(line: str) -> str:
    """The line without any indent, quote or list-item prefix (#254 self-review: a setext
    underline or HTML in a list item or quote is refused as at the top level)."""
    return PREFIX_RE.sub("", line, count=1)


def under_text(above: str) -> bool:
    """Whether a '---' or '===' under `above` could underline it as a setext heading."""
    return bool(inner(above).strip()) and not level(inner(above))


def level(line: str) -> int:
    """An ATX heading's level, or 0 for any other line."""
    m = HEADING_RE.match(line)
    return len(m.group(1)) if m else 0


def plan_slices(adr_text: str) -> set[str]:
    """The slices with a row in ADR-001's slice-plan table, and nowhere else.

    The plan is the GFM table after the one line '<!-- slice-plan -->' in §10 and one blank
    line (or a one-line comment): a '| slice |' header and a delimiter row with as many
    cells (#254 F1), with rows up to a blank line or the end. Both blanks are read as
    written: a fence or a longer comment after the marker fails, after the rows a fence or
    any comment does, and so does a line of only '|', which ends the table early (round 5
    F1, F2). A line at column 0 starts a top-level block unless an
    open fence or comment holds it, and the gate rejects other HTML blocks, so no list,
    quote or section end needs guessing. Only one line may read as a '10.' heading, at any
    level, indent or in a list or quote, and it is '## 10. ' at column 0 (#254 F2); no
    heading of level 1 or 2, read the same way, may lie between it and the marker (F4). A
    row counts if its first cell, trimmed of spaces and tabs, starts '**S<N>**' (F3), and
    the delimiter's cells may hold only spaces and tabs around the dashes (F2). Fenced code
    and HTML comments don't count. A '10.1' heading is another section (round 5 F4).
    """
    lines = blocks(adr_text)
    heads = [i for i, ln in enumerate(lines) if SECTION_10_RE.match(ln)]
    if len(heads) != 1 or not lines[heads[0]].startswith("## 10. "):
        raise CheckError(
            f"ADR-001 needs exactly one '10.' heading, spelled '## 10. ' (has {len(heads)})"
        )
    marks = [i for i, ln in enumerate(lines) if ln == PLAN_MARK]
    if len(marks) != 1 or adr_text.count(PLAN_MARK) != 1:
        raise CheckError(f"ADR-001 needs exactly one '{PLAN_MARK}' line, outside code and comments")
    head, mark = heads[0], marks[0]
    if mark < head or any(H1_H2_RE.match(ln) for ln in lines[head + 1 : mark]):
        raise CheckError(f"ADR-001:{mark + 1}: '{PLAN_MARK}' must be in §10")
    rows = lines[mark + 1 :] + ["", "", ""]  # the end of the file reads as blank lines
    # blocks() blanks a fence or a comment; the boundaries need the line as written (F2).
    source = physical(adr_text)[mark + 1 :] + ["", "", ""]
    header = gfm_cells(rows[1]) if rows[1].startswith("|") else [""]
    if (
        not (blank(source[0]) or one_line_comment(source[0]))
        or header[0].strip(" \t").lower() != "slice"
        or not rows[2].startswith("|")
        or len(gfm_cells(rows[2])) != len(header)
        or not all(DELIMITER_RE.fullmatch(c) for c in gfm_cells(rows[2]))
    ):
        raise CheckError(
            f"ADR-001:{mark + 2}: '{PLAN_MARK}' needs a blank line, then the '| slice |' "
            "header and a delimiter row with as many cells, at column 0"
        )
    slices, i = set(), 3
    # A line of only '|' ends a GFM table; '||' is still a row (#254 round 5 F1). cmark-gfm
    # may end a cell at '\v' or '\f' too, so '|' with those ends the plan and fails.
    while rows[i].startswith("|") and rows[i].strip(" \t\v\f") != "|":
        m = SLICE_CELL_RE.fullmatch(gfm_cells(rows[i])[0].strip(" \t"))
        if m:
            slices.add(m.group(1))
        i += 1
    if not blank(source[i]):
        raise CheckError(f"ADR-001:{mark + 2 + i}: the slice plan must end at a blank line")
    return slices


def one_line_comment(line: str) -> bool:
    """Whether a line is a comment that opens at column 0 and closes on the same line."""
    return line.startswith("<!--") and "-->" in line[2:]


def load_tds(td_dir: Path, adr: Path) -> list[TD]:
    files = sorted(td_dir.glob("TD-slice-*.md"))
    tds = [parse_td(p.name, p.read_text(encoding="utf-8")) for p in files]
    slices = plan_slices(adr.read_text(encoding="utf-8"))
    for td in tds:
        if td.slice not in slices:
            raise CheckError(f"{td.name}: slice {td.slice} has no row in ADR-001 §10")
    check_unique(tds)
    return tds


def git(*args: str) -> bytes:
    r = subprocess.run(["git", *args], capture_output=True, check=False)
    if r.returncode:
        raise CheckError(f"git {args[0]} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def load_base_tds(base: str, td_dir: Path) -> list[TD]:
    out = git("ls-tree", "-z", "--name-only", base, "--", f"{td_dir.as_posix()}/")
    names = [Path(p.decode()).name for p in out.split(b"\0") if p]
    tds = []
    for name in sorted(n for n in names if n.startswith("TD-slice-") and n.endswith(".md")):
        text = git("show", f"{base}:{td_dir.as_posix()}/{name}").decode("utf-8")
        try:
            tds.append(parse_td(name, text, require_flag=False))
        except CheckError as e:
            raise CheckError(f"the base commit's {e}") from e
    return tds


def junit_results(path: Path) -> tuple[dict[str, list[str]], dict[str, list[str]], int]:
    """Return ({id: passing tests}, {id: tests that didn't pass}, test-case count)."""
    try:
        # The file is this run's own JUnit output. Python's expat (2.4.1 and later) limits
        # entity expansion, and the job holds a read-only token.
        root = ET.parse(path).getroot()  # nosec B314 # own JUnit output, see above
    except (OSError, ET.ParseError) as e:
        raise CheckError(f"JUnit file {path}: {type(e).__name__}: {e}") from e
    if root.tag not in ("testsuites", "testsuite"):
        raise CheckError(f"JUnit file {path}: unexpected root element <{root.tag}>")
    passed: dict[str, list[str]] = {}
    other: dict[str, list[str]] = {}
    cases = list(root.iter("testcase"))
    if not cases:
        raise CheckError(f"JUnit file {path}: no test cases")
    for case in cases:
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        ok = not any(case.find(tag) is not None for tag in ("failure", "error", "skipped"))
        for prop in case.iter("property"):
            if prop.get("name") == "td":
                (passed if ok else other).setdefault(prop.get("value", ""), []).append(name)
    return passed, other, len(cases)


def needs_errors(raw: str | None) -> list[str]:
    """Every job in the workflow's `needs` context that did not succeed."""
    if raw is None:
        return []
    try:
        needs = json.loads(raw)
        results = {job: v["result"] for job, v in needs.items()}
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        raise CheckError(f"NEEDS is not the workflow's needs context: {e}") from e
    if not results:
        raise CheckError("NEEDS lists no jobs")
    return [
        f"job {job} did not succeed ({result}), so its test results can't be read"
        for job, result in sorted(results.items())
        if result != "success"
    ]


def waivers(body: str) -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {"TD-ID-REMOVED": {}, "TD-ENFORCEMENT-OFF": {}}
    for line in body.splitlines():
        m = WAIVER_RE.match(line.strip())
        if m:
            found[m.group(1)][m.group(2)] = m.group(3).strip()
    return found


def shrink_errors(base: list[TD], head: list[TD], body: str) -> list[str]:
    """Removed IDs, enforced IDs moved out of enforcement, and turned-off enforcement,
    each without a PR-body waiver."""
    w = waivers(body)
    errors = []
    head_owner = {tid: td for td in head for tid in td.ids}
    head_by_name = {td.name: td for td in head}
    for td in base:
        for tid in sorted(td.ids):
            if tid in w["TD-ID-REMOVED"]:
                continue
            now_in = head_owner.get(tid)
            if now_in is None:
                errors.append(
                    f"{tid} ({td.name}) was removed; add a PR-body line "
                    f"'TD-ID-REMOVED: {tid} - <reason>'"
                )
            elif td.enforced and now_in.name != td.name and not now_in.enforced:
                errors.append(
                    f"{tid} moved from {td.name} ('Enforced: yes' on the base) to "
                    f"{now_in.name} ('Enforced: no'), so nothing requires its test any more; "
                    f"add a PR-body line 'TD-ID-REMOVED: {tid} - <reason>'"
                )
        now = head_by_name.get(td.name)
        if td.enforced and (now is None or not now.enforced):
            if td.name not in w["TD-ENFORCEMENT-OFF"]:
                errors.append(
                    f"{td.name} was 'Enforced: yes' on the base; add a PR-body line "
                    f"'TD-ENFORCEMENT-OFF: {td.name} - <reason>'"
                )
    return errors


def pr_body(env: Mapping[str, str]) -> str:
    """The PR body, read from the file PR_BODY_FILE names; no file named means no body."""
    path = env.get("PR_BODY_FILE", "")
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise CheckError(f"PR_BODY_FILE {path}: {type(e).__name__}: {e}") from e


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--junit", type=Path, action="append", default=[])
    ap.add_argument("--check-needs", action="store_true")
    ap.add_argument("--td-dir", type=Path, default=TD_DIR)
    ap.add_argument("--adr", type=Path, default=ADR)
    a = ap.parse_args(argv)
    env = os.environ
    errors: list[str] = []
    try:
        needs = needs_errors(env.get("NEEDS"))
        if a.check_needs:
            for err in needs:
                print(f"::error::td-test-ids: {err}")
            if not needs:
                print("td-test-ids: every job it reads succeeded")
            return 1 if needs else 0
        if not a.junit:
            raise CheckError("give at least one --junit file")
        errors += needs
        tds = load_tds(a.td_dir, a.adr)
        passed, other, count = {}, {}, 0
        for path in a.junit:
            p, o, n = junit_results(path)
            for tid, tests in p.items():
                passed.setdefault(tid, []).extend(tests)
            for tid, tests in o.items():
                other.setdefault(tid, []).extend(tests)
            count += n
        known = {tid for td in tds for tid in td.ids}
        for tid in sorted((set(passed) | set(other)) - known):
            tests = ", ".join(passed.get(tid, []) + other.get(tid, []))
            errors.append(f"{tid} is named by a test but listed in no TD ({tests})")
        for td in tds:
            missing = sorted(set(td.ids) - set(passed))
            if not td.enforced:
                print(
                    f"::notice::{td.name} ({td.slice}) is 'Enforced: no': {len(td.ids)} IDs, "
                    f"{len(td.ids) - len(missing)} discharged; missing IDs fail only once "
                    "the TD says 'Enforced: yes'"
                )
                continue
            for tid in missing:
                why = f" (did not pass: {', '.join(other[tid])})" if tid in other else ""
                errors.append(f"{tid} ({td.name}) has no passing test{why}")
        event = env.get("EVENT", "")
        if event == "pull_request":
            base = env.get("BASE_SHA", "")
            if not SHA_RE.fullmatch(base):
                raise CheckError("BASE_SHA must be a 40-character commit SHA")
            errors += shrink_errors(load_base_tds(base, a.td_dir), tds, pr_body(env))
        elif event == "push":
            print(
                "::notice::push to main: the removal and enforcement checks run on pull "
                "requests only (main changes only by pull request)"
            )
        else:
            raise CheckError(f"unexpected EVENT {event!r}")
    except CheckError as e:
        print(f"::error::td-test-ids: {e}")
        return 1
    for err in errors:
        print(f"::error::td-test-ids: {err}")
    if errors:
        return 1
    print(
        f"td-test-ids: {len(tds)} TD(s), {count} test cases read from {len(a.junit)} "
        "JUnit file(s); every check passed"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
