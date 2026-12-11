#!/usr/bin/env python3
"""The mutation gate's mutmut boundary (#239; TD-slice-1 Appendix B). Run from a package
directory (node/), under the package's environment, by tools/ci/mutation.py only:

    mutmut_shard.py names <file>...     print, as JSON, the sorted mutant names mutmut
                                        generates for each file (paths relative to here)
    mutmut_shard.py stats <names.json>  print, as JSON, `mutmut export-cicd-stats`'s nine
                                        counts over these mutants only, from mutants/*.meta

This is the only gate code that imports mutmut (pinned in uv.lock): `names` uses mutmut's own
generator and naming, `stats` its own exit-code table, so a shard counts exactly as the
single-runner export did. mutation.py itself stays standard-library only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

EXPORT_KEYS = (
    "killed",
    "survived",
    "total",
    "no_tests",
    "skipped",
    "suspicious",
    "timeout",
    "check_was_interrupted_by_user",
    "segfault",
)


def names(files: list[str]) -> dict[str, list[str]]:
    from mutmut.configuration import reset_config
    from mutmut.mutation.file_mutation import mutate_file_contents
    from mutmut.utils.format_utils import get_mutant_name

    reset_config()
    out: dict[str, list[str]] = {}
    for rel in files:
        code = Path(rel).read_text(encoding="utf-8")
        made = mutate_file_contents(rel, code, covered_lines=None, coverage_excluded_lines=None)
        out[rel] = sorted(get_mutant_name(Path(rel), n) for n in made.mutant_names)
    return out


def stats(wanted: list[str]) -> dict[str, int]:
    from mutmut.stats import status_by_exit_code

    codes: dict[str, object] = {}
    for meta in sorted(Path("mutants").rglob("*.py.meta")):
        found = json.loads(meta.read_text(encoding="utf-8"))["exit_code_by_key"]
        codes.update(found)
    missing = [n for n in wanted if n not in codes]
    if missing:
        raise SystemExit(f"{len(missing)} planned mutants have no mutmut record, e.g. {missing[0]}")
    counts = dict.fromkeys(status_by_exit_code.values(), 0)
    for n in wanted:
        counts[status_by_exit_code[codes[n]]] += 1
    out = {k: counts.get(k.replace("_", " "), 0) for k in EXPORT_KEYS if k != "total"}
    # As mutmut's export: total counts every mutant, also those the nine keys leave out
    # (not checked, caught by type check), so the gate's sum check catches them.
    out["total"] = len(wanted)
    return out


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "names":
        print(json.dumps(names(argv[1:])))
        return 0
    if len(argv) == 2 and argv[0] == "stats":
        wanted = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        print(json.dumps(stats(wanted)))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
