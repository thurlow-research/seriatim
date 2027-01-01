#!/usr/bin/env python3
"""Add the TD test IDs to bats' JUnit report (TD-slice-6 §9; SPEC REQ-63).

    bats_td.py <report.xml> <out.xml> [--expect ID ...]

Standard library only. A bats test declares its IDs at the start of its name, in brackets:
`@test "[MC1] ..."`, or `@test "[MC1] [MC2] ..."`. The IDs end at the first thing that isn't
one, and nothing else is read for them. Each ID becomes a `td` property on the test case,
which `td_test_ids.py` reads as it reads pytest's; bats' `failure` and `skipped` elements
are kept, so such a case discharges nothing.

A missing, empty or malformed report, or one with no test, fails and writes nothing.
`--expect` also fails unless the passing tests declare exactly those IDs; CI uses it to
check the reading against a real bats run.
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# The same shape as td_test_ids.ID_RE; a test keeps the two equal.
ID_RE = re.compile(r"^[A-Z]{1,4}(?:-[A-Z]{1,6})?[0-9]{1,3}[a-z]?$")
# One bracket group and the spaces after it.
GROUP_RE = re.compile(r"\[([^\[\]]*)\][ \t]*")
NOT_PASSED = ("failure", "error", "skipped")


def test_ids(name: str) -> list[str]:
    """The TD IDs a test name declares, in order, each once."""
    ids: list[str] = []
    end = 0
    while (group := GROUP_RE.match(name, end)) and ID_RE.fullmatch(group[1]):
        ids.append(group[1])
        end = group.end()
    return list(dict.fromkeys(ids))


def convert(source: Path, target: Path) -> tuple[int, set[str]]:
    """Write `source` to `target` with the IDs. Return (cases, IDs of the passing ones).

    Raises OSError, ValueError or ET.ParseError.
    """
    # The file is the report bats wrote for this run's own tests. Python's expat (2.4.1 and
    # later) limits entity expansion, and the job holds a read-only token.
    tree = ET.parse(source)  # nosec B314 # own bats report, see above
    cases = list(tree.getroot().iter("testcase"))
    if not cases:
        raise ValueError("no test cases")
    passed: set[str] = set()
    for case in cases:
        ids = test_ids(case.get("name", ""))
        if not ids:
            continue
        if all(case.find(tag) is None for tag in NOT_PASSED):
            passed.update(ids)
        properties = ET.SubElement(case, "properties")
        for tid in ids:
            ET.SubElement(properties, "property", name="td", value=tid)
    tree.write(target, encoding="utf-8", xml_declaration=True)
    return len(cases), passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bats_td.py")
    parser.add_argument("report", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--expect", nargs="+", metavar="ID")
    args = parser.parse_args(argv)
    try:
        cases, passed = convert(args.report, args.out)
    except (OSError, ValueError, ET.ParseError) as e:
        print(f"::error::bats_td: {args.report}: {type(e).__name__}: {e}")
        return 1
    print(f"bats_td: {cases} test cases; passing IDs: {', '.join(sorted(passed)) or 'none'}")
    if args.expect is not None and passed != set(args.expect):
        print(f"::error::bats_td: expected the passing IDs {', '.join(sorted(args.expect))}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
