#!/usr/bin/env python3
"""Write Pester's results as JUnit with the TD test IDs (TD-slice-5 §9; SPEC REQ-63).

    pester_td.py <results.json> <out.xml> [--expect ID ...]

Standard library only. `run_pester.ps1` writes the input: one object per test, with its `It`
`name` as written, its `path` (the block and test names joined by dots), `file` and `result`.
A test declares its IDs at the start of that name, in brackets: `It '[WC1] ...'`, or
`It '[WC1] [WC2] ...'`. Nothing else is read for IDs, neither the path nor a block name. The
IDs end at the first thing that isn't one, so `It '[string] [WC1] ...'` declares none. Each
ID becomes a `td` property on the test case, which `td_test_ids.py` reads as it reads
pytest's. Only `Passed` passes.

A missing, empty or malformed input, or one with no test, fails and writes nothing.
`--expect` also fails unless the passing tests declare exactly those IDs; CI uses it to
check the reading against a real Pester run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# The same shape as td_test_ids.ID_RE; a test keeps the two equal.
ID_RE = re.compile(r"^[A-Z]{1,4}(?:-[A-Z]{1,6})?[0-9]{1,3}[a-z]?$")
# One bracket group and the spaces after it.
GROUP_RE = re.compile(r"\[([^\[\]]*)\][ \t]*")
FIELDS = ("name", "path", "file", "result")


def test_ids(name: str) -> list[str]:
    """The TD IDs an `It` name declares, in order, each once."""
    ids: list[str] = []
    end = 0
    while (group := GROUP_RE.match(name, end)) and ID_RE.fullmatch(group[1]):
        ids.append(group[1])
        end = group.end()
    return list(dict.fromkeys(ids))


def convert(source: Path, target: Path) -> tuple[int, set[str]]:
    """Write `source` to `target` as JUnit. Return (cases, IDs of the passing ones).

    Raises OSError or ValueError.
    """
    # Windows PowerShell 5.1 writes UTF-8 with a BOM.
    cases = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("no test cases")
    suites = ET.Element("testsuites", name="Pester")
    suite = ET.SubElement(suites, "testsuite", name="Pester")
    passed: set[str] = set()
    for case in cases:
        if not isinstance(case, dict) or not all(isinstance(case.get(f), str) for f in FIELDS):
            raise ValueError(f"a test case lacks one of {', '.join(FIELDS)}")
        element = ET.SubElement(suite, "testcase", name=case["path"], classname=case["file"])
        if case["result"] != "Passed":
            ET.SubElement(element, "failure" if case["result"] == "Failed" else "skipped")
        ids = test_ids(case["name"])
        if not ids:
            continue
        if case["result"] == "Passed":
            passed.update(ids)
        properties = ET.SubElement(element, "properties")
        for tid in ids:
            ET.SubElement(properties, "property", name="td", value=tid)
    ET.ElementTree(suites).write(target, encoding="utf-8", xml_declaration=True)
    return len(cases), passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pester_td.py")
    parser.add_argument("results", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--expect", nargs="+", metavar="ID")
    args = parser.parse_args(argv)
    try:
        cases, passed = convert(args.results, args.out)
    except (OSError, ValueError) as e:
        print(f"::error::pester_td: {args.results}: {type(e).__name__}: {e}")
        return 1
    print(f"pester_td: {cases} test cases; passing IDs: {', '.join(sorted(passed)) or 'none'}")
    if args.expect is not None and passed != set(args.expect):
        print(f"::error::pester_td: expected the passing IDs {', '.join(sorted(args.expect))}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
