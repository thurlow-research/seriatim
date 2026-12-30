"""Draw the mutant sample of the mutkill experiment (#335; README.md, "Sample").

Standard library only.

    sample.py --root <tree> --commit <sha> <survivors-dir> <set-aside.json> <out.json>

``<tree>`` is a Git repository holding ``<sha>``, the commit the mutants were made from.  The
sources are read from that commit, not from the working tree, and every survivor's diff must
fit them.
``<survivors-dir>`` holds one
``{"name": ..., "diff": ...}`` file per surviving mutant.  ``<set-aside.json>`` maps a mutant's
name to the written reason a person set it aside (it is equivalent, or nothing can kill it).

The order depends only on the seed and each mutant's name, so setting one aside moves no other:
judge the sample this prints, add the equivalent ones to the set-aside file and draw again, and
the next in order take their places.
"""

from __future__ import annotations

import argparse
import ast
import functools
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tokenize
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


def _git(root: Path, *args: str) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    command = ("git", "--no-replace-objects", "-C", str(root), *args)
    try:
        return subprocess.run(command, env=env, check=True, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"git {args[0]} failed in {root}: {args[-1]}") from error


def resolve_commit(root: Path, commit: str) -> str:
    """The full SHA of ``commit``, refused if it names no commit in ``root``."""
    found = _git(root, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    return found.decode("ascii").strip()


def source_reader(root: Path, commit: str) -> Callable[[str], str]:
    """A module's source as the commit holds it."""

    @functools.cache
    def read(module: str) -> str:
        path = f"{commit}:node/seriatim_node/{module}.py"
        return _git(root, "cat-file", "blob", path).decode("utf-8")

    return read


def _string_lines(source: str) -> set[int]:
    """The lines that start in a string's text: their leading spaces are the string's own.

    The code inside an f-string's braces is code, and is dedented like any other line.
    """
    inside: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(source, newline=None).readline):
        kind = tokenize.tok_name[token.type]
        if kind in ("STRING", "FSTRING_MIDDLE"):
            inside.update(range(token.start[0] + 1, token.end[0] + 1))
    return inside


def _is_outside(line: str, indent: int) -> bool:
    """A blank line, or a comment no deeper than the function (not the body before it)."""
    rest = line.lstrip()
    return not rest or (rest.startswith("#") and len(line) - len(rest) <= indent)


class Block(NamedTuple):
    """A function's place in its module: ``lines[first:last]``, indented by ``indent``."""

    first: int
    last: int
    indent: str
    text: list[str]  # the function alone, as mutmut renders it


def function_text(source: str, name: str, lines_of: Callable[[str], list[str]]) -> list[str]:
    """The lines mutmut diffs for the mutant ``name``: its function, alone."""
    return function_block(source, name, lines_of).text


def function_block(source: str, name: str, lines_of: Callable[[str], list[str]]) -> Block:
    """Where the function of the mutant ``name`` is, and the lines mutmut diffs.

    A name defined twice is refused: a diff could fit the definition mutmut did not read.

    mutmut renders the function by itself (the comments above it included, dedented, stripped),
    so a hunk's line numbers count from the function and not from the file.
    """
    key = name.partition("__mutmut_")[0].rpartition(".")[2]
    parts = key.split("ǁ")
    if len(parts) == 3:
        owner, wanted = parts[1], parts[2]
    else:
        owner, wanted = None, key.removeprefix("x_")
    body = ast.parse(source).body
    if owner is not None:
        classes = [c for c in body if isinstance(c, ast.ClassDef) and c.name == owner]
        if len(classes) > 1:
            raise ValueError(f"{name}: class {owner} is defined more than once")
        body = [n for c in classes for n in c.body]
    found = [
        n
        for n in body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == wanted
    ]
    if len(found) != 1:
        raise ValueError(f"{name}: the recorded commit defines it {len(found)} times, not once")
    node = found[0]
    lines = lines_of(source)
    verbatim = _string_lines(source)
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 1
    while first and _is_outside(lines[first - 1], node.col_offset):
        first -= 1
    last = node.end_lineno or node.lineno
    while last < len(lines):
        rest = lines[last].lstrip()
        if rest and not (rest.startswith("#") and len(lines[last]) - len(rest) > node.col_offset):
            break
        last += 1
    indent = " " * node.col_offset
    dedented = [
        line if number in verbatim else line.removeprefix(indent)
        for number, line in enumerate(lines[first:last], start=first + 1)
    ]
    # The strip drops blank lines at both ends, so the block is narrowed to match.
    while not lines[first].strip():
        first += 1
    while not lines[last - 1].strip():
        last -= 1
    return Block(first, last, indent, lines_of("\n".join(dedented).strip()))


def mutate(source: str, mutant: Mutant) -> str:
    """The module's ``source`` with ``mutant`` applied.  The diff must fit (``fit_checker``)."""
    tool = _survivors_tool()
    block = function_block(source, mutant.name, tool._lines)
    text = list(block.text)
    for start, old, new in reversed(hunks(mutant.diff, tool)):
        # An empty old side slices equal at any offset, so its position is bounded too.
        inside = 0 < start <= len(block.text) + 1
        if not inside or text[start - 1 : start - 1 + len(old)] != old:
            raise ValueError(f"{mutant.name}: its diff does not fit the recorded commit")
        text[start - 1 : start - 1 + len(old)] = new
    verbatim = _string_lines("\n".join(text))
    lines = tool._lines(source)
    lines[block.first : block.last] = [
        block.indent + line if line and number not in verbatim else line
        for number, line in enumerate(text, start=1)
    ]
    return "\n".join(lines)


def hunks(diff: str, tool: Any) -> list[tuple[int, list[str], list[str]]]:
    """Each hunk's first old line number, its old side (context and removed lines) and its new
    side (context and added lines)."""
    lines = tool._lines(diff)
    if lines and lines[-1] == "":
        lines.pop()
    found: list[tuple[int, list[str], list[str]]] = []
    i = 0
    while i < len(lines):
        header = tool.HUNK_RE.match(lines[i])
        i += 1
        if header is None:
            if not found and lines[i - 1].startswith(("--- ", "+++ ")):
                continue
            raise ValueError("not a unified diff")
        want_old = 1 if header.group(2) is None else int(header.group(2))
        want_new = 1 if header.group(4) is None else int(header.group(4))
        old: list[str] = []
        new: list[str] = []
        while len(old) < want_old or len(new) < want_new:
            if i >= len(lines) or lines[i][:1] not in ("-", "+", " ", ""):
                raise ValueError("a hunk is shorter than its header")
            tag, text = lines[i][:1], lines[i][1:]
            i += 1
            if tag != "+":
                old.append(text)
            if tag != "-":
                new.append(text)
        if len(old) != want_old or len(new) != want_new:
            raise ValueError("a hunk does not add up to its header")
        # An empty old side names the line it follows.
        found.append((int(header.group(1)) if want_old else int(header.group(1)) + 1, old, new))
    if not found:
        raise ValueError("not a unified diff")
    return found


def fit_checker(read: Callable[[str], str]) -> Callable[[Mutant], None]:
    """Refuse a mutant whose diff does not sit, line for line, in its function."""
    tool = _survivors_tool()

    def check(mutant: Mutant) -> None:
        source = read(module_of(mutant.name))
        try:
            parsed = hunks(mutant.diff, tool)
        except ValueError as error:
            raise ValueError(f"{mutant.name}: {error}") from error
        text = function_text(source, mutant.name, tool._lines)
        # An empty old side slices equal at any offset, so its position is bounded too.
        if not all(
            0 < n <= len(text) + 1 and text[n - 1 : n - 1 + len(old)] == old for n, old, _ in parsed
        ):
            raise ValueError(f"{mutant.name}: its diff does not fit the recorded commit")

    return check


def classifier(read: Callable[[str], str]) -> Callable[[Mutant], str]:
    """``survivors.classify`` over the sources ``read`` gives.

    No test texts are passed, so it never answers ``platform-unreachable``: the protocol sets
    aside message-only mutants, and a person sets aside the rest.
    """
    tool = _survivors_tool()

    def classify(mutant: Mutant) -> str:
        return str(tool.classify(mutant.diff, read(module_of(mutant.name))))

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
    parser.add_argument("--commit", required=True, help="the commit the mutants were made from")
    parser.add_argument("survivors", type=Path)
    parser.add_argument("set_aside", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    text = args.set_aside.read_text(encoding="utf-8")
    aside = json.loads(text, object_pairs_hook=_no_repeats)
    mutants = load_mutants(args.survivors)
    commit = resolve_commit(args.root, args.commit)
    read = source_reader(args.root, commit)
    check = fit_checker(read)
    for mutant in mutants:  # the whole pool: the digest and counts record all of it
        check(mutant)
    sample = draw(mutants, classifier(read), aside)
    survivors = {m: sum(module_of(x.name) == m for x in mutants) for m in MODULES}
    doc = {
        "seed": SEED,
        "commit": commit,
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
