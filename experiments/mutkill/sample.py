"""Draw the mutant sample of the mutkill experiment (#335; README.md, "Sample").

Standard library only.

    sample.py --root <tree> --commit <sha> <survivors-dir> <set-aside.json> <out.json>

``<tree>`` is a checkout of the commit the mutants were made from.  ``<survivors-dir>`` holds one
``{"name": ..., "diff": ...}`` file per surviving mutant.  ``<set-aside.json>`` maps a mutant's
name to the written reason a person set it aside (it is equivalent, or nothing can kill it).

The order depends only on the seed and each mutant's name, so setting one aside moves no other:
judge the sample this prints, add the equivalent ones to the set-aside file and draw again, and
the next in order take their places.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

# Committed before the sample is drawn.  The 2026-12-15/16 round ran mutmut on auth, capacity,
# capture, config, gate, num_ctx, nvidia and state, so none of those is here.  __init__ and
# __main__ have no function to mutate.
MODULES = ("admin", "app", "apple", "exposure", "host", "probe_raw", "proxy", "status")
SEED = 335
SIZE = 60


class Mutant(NamedTuple):
    name: str
    diff: str


class Sample(NamedTuple):
    taken: list[str]
    set_aside: list[tuple[str, str]]


def module_of(name: str) -> str:
    """``seriatim_node.proxy.x_f__mutmut_1`` -> ``proxy``; anything outside the list is refused."""
    parts = name.split(".")
    if len(parts) < 3 or parts[0] != "seriatim_node" or parts[1] not in MODULES:
        raise ValueError(f"not a mutant of a sampled module: {name}")
    return parts[1]


def order(names: list[str], seed: int = SEED) -> list[str]:
    return sorted(names, key=lambda n: hashlib.sha256(f"{seed}:{n}".encode()).hexdigest())


def draw(
    mutants: list[Mutant],
    classify: Callable[[Mutant], str],
    aside: Mapping[str, str],
    size: int = SIZE,
) -> Sample:
    """The first ``size`` killable mutants in the seeded order, and those set aside on the way.

    ``classify`` gives ``tools/ci/survivors.py``'s class of a mutant.  A mutant nobody reached is
    in neither list.
    """
    by_name = {m.name: m for m in mutants}
    if len(by_name) != len(mutants):
        raise ValueError("a mutant is listed twice")
    for name in by_name:
        module_of(name)
    unknown = sorted(set(aside) - set(by_name))
    if unknown:
        raise ValueError(f"set aside but not a survivor: {', '.join(unknown)}")
    blank = sorted(n for n, r in aside.items() if not isinstance(r, str) or not r.strip())
    if blank:
        raise ValueError(f"set aside with no reason: {', '.join(blank)}")
    taken: list[str] = []
    set_aside: list[tuple[str, str]] = []
    for name in order(list(by_name)):
        if len(taken) == size:
            break
        if name in aside:
            set_aside.append((name, aside[name]))
            continue
        kind = classify(by_name[name])
        if kind == "behavioural":
            taken.append(name)
        else:
            set_aside.append((name, kind))
    return Sample(taken, set_aside)


def _survivors_tool() -> Any:
    path = Path(__file__).resolve().parents[2] / "tools" / "ci" / "survivors.py"
    spec = importlib.util.spec_from_file_location("mutkill_survivors", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def classifier(root: Path) -> Callable[[Mutant], str]:
    """``survivors.classify`` over the sources of the tree at ``root``.

    No test texts are passed, so it never answers ``platform-unreachable``: the protocol sets
    aside message-only mutants, and a person sets aside the rest.  A mutant whose removed lines
    are not in the source comes from another commit, and is refused.
    """
    tool = _survivors_tool()

    def classify(mutant: Mutant) -> str:
        path = root / "node" / "seriatim_node" / f"{module_of(mutant.name)}.py"
        source = path.read_text(encoding="utf-8")
        old = tool.changed_lines(mutant.diff)[0]
        lines = {line.strip() for line in source.splitlines()}
        if not old or any(line.strip() not in lines for line in old):
            raise ValueError(f"{mutant.name}: its diff does not fit {path}")
        return str(tool.classify(mutant.diff, source))

    return classify


def digest(mutants: list[Mutant]) -> str:
    """One hash of the whole survivor set, so a later draw can be checked against it."""
    return hashlib.sha256(json.dumps(sorted(mutants)).encode()).hexdigest()


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError("a name is set aside twice")
    return dict(pairs)


def load_mutants(directory: Path) -> list[Mutant]:
    mutants = []
    for path in sorted(directory.glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        mutants.append(Mutant(doc["name"], doc["diff"]))
    if not mutants:
        raise ValueError(f"no survivors in {directory}")
    return mutants


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--commit", required=True, help="the commit of --root, recorded")
    parser.add_argument("survivors", type=Path)
    parser.add_argument("set_aside", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    text = args.set_aside.read_text(encoding="utf-8")
    aside = json.loads(text, object_pairs_hook=_no_repeats)
    mutants = load_mutants(args.survivors)
    sample = draw(mutants, classifier(args.root), aside)
    survivors = {m: sum(module_of(x.name) == m for x in mutants) for m in MODULES}
    doc = {
        "seed": SEED,
        "commit": args.commit,
        "survivors_sha256": digest(mutants),
        "survivors": survivors,
        "sample": sample.taken,
        "set_aside": [{"name": n, "reason": r} for n, r in sample.set_aside],
    }
    args.out.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    print(f"sample {len(sample.taken)} of {SIZE}, set aside {len(sample.set_aside)}")
    print("survivors: " + ", ".join(f"{m} {n}" for m, n in survivors.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
