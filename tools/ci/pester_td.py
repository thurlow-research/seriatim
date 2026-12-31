#!/usr/bin/env python3
"""Add the TD test IDs to Pester's JUnit report (TD-slice-5 §9; SPEC REQ-63). Standard library only.

    pester_td.py <pester.xml> <out.xml>

A Pester test declares its IDs at the start of its `It` name, in brackets: `It '[WC1] ...'`,
or `It '[WC1] [WC2] ...'`. Pester names a test case by its path, the block names and the `It`
name joined by dots, so the IDs are the bracket groups that follow a dot. A group that isn't
shaped like a TD ID (`[string]`) is not one. Each ID becomes a `td` property on the test case,
which `td_test_ids.py` reads as it reads pytest's.

A missing, empty or malformed report, or one with no test case, fails and writes nothing.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# The same shape as td_test_ids.ID_RE; a test keeps the two equal.
ID_RE = re.compile(r"^[A-Z]{1,4}(?:-[A-Z]{1,6})?[0-9]{1,3}[a-z]?$")
# The bracket groups that open a name: at least one dot comes first, since an `It` always sits
# in a block, so the top block's own name is never read.
LEADING_RE = re.compile(r"\.((?:\[[^\[\]]*\][ \t]*)+)")
GROUP_RE = re.compile(r"\[([^\[\]]*)\]")


def test_ids(name: str) -> list[str]:
    """The TD IDs a Pester test-case name declares, in order, each once."""
    found = [
        group
        for run in LEADING_RE.findall(name)
        for group in GROUP_RE.findall(run)
        if ID_RE.fullmatch(group)
    ]
    return list(dict.fromkeys(found))


def annotate(source: Path, target: Path) -> tuple[int, int]:
    """Write `source` to `target` with the `td` properties. Return (cases, cases with an ID).

    Raises OSError, ET.ParseError or ValueError.
    """
    # The file is this job's own Pester output.
    tree = ET.parse(source)  # nosec B314 # own JUnit output
    root = tree.getroot()
    if root.tag not in ("testsuites", "testsuite"):
        raise ValueError(f"unexpected root element <{root.tag}>")
    cases = list(root.iter("testcase"))
    if not cases:
        raise ValueError("no test cases")
    tagged = 0
    for case in cases:
        ids = test_ids(case.get("name", ""))
        if not ids:
            continue
        tagged += 1
        properties = ET.SubElement(case, "properties")
        for tid in ids:
            ET.SubElement(properties, "property", name="td", value=tid)
    tree.write(target, encoding="utf-8", xml_declaration=True)
    return len(cases), tagged


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print("usage: pester_td.py <pester.xml> <out.xml>", file=sys.stderr)
        return 2
    try:
        cases, tagged = annotate(Path(args[0]), Path(args[1]))
    except (OSError, ET.ParseError, ValueError) as e:
        print(f"::error::pester_td: {args[0]}: {type(e).__name__}: {e}")
        return 1
    print(f"pester_td: {cases} test cases, {tagged} with TD IDs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
