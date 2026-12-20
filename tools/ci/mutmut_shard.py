#!/usr/bin/env python3
"""The mutation gate's mutmut boundary (#239; TD-slice-1 Appendix B). Run from a package
directory (node/), under the package's environment, by tools/ci/mutation.py only:

    mutmut_shard.py names <file>...     print, as JSON, the sorted mutant names mutmut
                                        generates for each file (paths relative to here)
    mutmut_shard.py stats <shard.json>  print, as JSON, `mutmut export-cicd-stats`'s nine
                                        counts over the shard's mutants only, from the
                                        planned files' mutants/<file>.meta records
                                        (in the changed-function scope, #240, the shard
                                        runs only its in-scope mutants; the rest stay
                                        unchecked and uncounted)
    mutmut_shard.py survivors <shard.json>
                                        print, as JSON, the shard's surviving mutants as
                                        {name, file, diff}, the diff from mutmut's own
                                        `show` (#324, report only)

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


def stats(files: list[str], generated: list[str], wanted: list[str]) -> dict[str, int]:
    """Count wanted (this shard's mutants) from the records of files. The records must hold
    exactly generated (every mutant the plan saw mutmut generate for these files, in scope
    or not, #240): a mutant mutmut made at run time that the plan never saw, and so never
    scoped, would go unscored."""
    from mutmut.stats import status_by_exit_code

    codes: dict[str, object] = {}
    for f in files:
        found = json.loads(Path("mutants", f"{f}.meta").read_text(encoding="utf-8"))
        codes.update(found["exit_code_by_key"])
    if set(codes) != set(generated):
        extra, lost = sorted(set(codes) - set(generated)), sorted(set(generated) - set(codes))
        raise SystemExit(
            f"mutmut's records don't match the plan: {len(extra)} unplanned, {len(lost)} "
            f"missing, e.g. {(extra + lost)[0]}"
        )
    if not set(wanted) <= set(generated):
        raise SystemExit("the shard names mutants the plan doesn't hold")
    counts = dict.fromkeys(status_by_exit_code.values(), 0)
    for n in wanted:
        counts[status_by_exit_code[codes[n]]] += 1
    out = {k: counts.get(k.replace("_", " "), 0) for k in EXPORT_KEYS if k != "total"}
    # As mutmut's export: total counts every mutant, also those the nine keys leave out
    # (not checked, caught by type check), so the gate's sum check catches them.
    out["total"] = len(wanted)
    return out


def survivors(files: list[str], wanted: list[str]) -> list[dict[str, str]]:
    """The wanted mutants that survived, with mutmut's own diff of each (the text `mutmut show`
    prints). A diff mutmut can't produce is empty: the classifier reads that as behavioural."""
    from mutmut.mutation.diff_apply import get_diff_for_mutant
    from mutmut.stats import status_by_exit_code

    found: list[dict[str, str]] = []
    keep = set(wanted)
    for f in files:
        meta = json.loads(Path("mutants", f"{f}.meta").read_text(encoding="utf-8"))
        for n, code in sorted(meta["exit_code_by_key"].items()):
            if n not in keep or status_by_exit_code[code] != "survived":
                continue
            try:
                diff = get_diff_for_mutant(n, path=Path(f))
            except Exception:  # noqa: BLE001 - report only: one bad diff must not hide the rest
                diff = ""
            found.append({"name": n, "file": f, "diff": diff})
    return found


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "names":
        print(json.dumps(names(argv[1:])))
        return 0
    if len(argv) == 2 and argv[0] == "stats":
        doc = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        print(json.dumps(stats(doc["files"], doc["generated"], doc["wanted"])))
        return 0
    if len(argv) == 2 and argv[0] == "survivors":
        doc = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        print(json.dumps(survivors(doc["files"], doc["wanted"])))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
