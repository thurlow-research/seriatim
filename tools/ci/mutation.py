#!/usr/bin/env python3
"""Mutation gate (SPEC REQ-61; TD-slice-1 Appendix B). Standard library only.

    mutation.py --base <sha>      run mutmut on the Python files changed since <sha> (one runner;
                                  always the files scope, so its score can differ either way
                                  from a PR's CI run, which scores the changed functions only)
    mutation.py --score <file>    only score an existing `mutmut export-cicd-stats` file

CI runs the same gate sharded (#239), in three modes:

    mutation.py --plan <out> --base <sha> --run <id>.<attempt> --scope functions|files
                [--github-output <file>]
        list the changed files' mutants (mutmut's own generator, through mutmut_shard.py),
        keep those in scope, and deal them round-robin into at most SHARDS_MAX shards; write
        the plan, and the shard indices as `shards=[...]` for the matrix. Pull requests use
        `functions` (#240): only the mutants of the functions and methods the diff touches,
        and every mutant of a file the PR adds. Pushes to main use `files`: every mutant of
        the changed files, the backstop.
    mutation.py --shard <k> --plan-file <plan> --out <fragment>
        run mutmut on shard k's mutants only and write their counts, bound to the plan
    mutation.py --shard-report <k> --plan-file <plan> --counts-file <fragment> --out <file>
        a step of its own after the counts are uploaded (#324): list and classify the shard's
        survivors, within one time budget, for the report; it never fails and holds up no score
    mutation.py --merge <dir> --plan-file <plan> --run <id>.<attempt> --scope functions|files
                [--summary <file>] [--survivors-in <dir>] [--survivors-out <file>]
        check that the plan has the scope the event needs, the jobs' results (NEEDS),
        that every shard reported exactly once for this plan and run, and that the counts
        add up to the plan; then score each package as below. A missing, failed,
        duplicated or foreign shard fails the gate.

For each package directory (node/, and gateway/ from S7) that has changed Python files, it
sets `[tool.mutmut] only_mutate` in that package's pyproject.toml to those files, runs
`mutmut run` and `mutmut export-cicd-stats` there, and scores the export:

    score = (killed + timeout) / (total - skipped)    at least `mutation` in ci/gates.toml

Per-mutant timeouts count as killed (ruled). Survivors, mutants with no covering test,
suspicious mutants and segfaults count against the score. A missing, malformed or
unknown-format export, or one whose categories don't add up to its total (unchecked
mutants), fails the job.

If the changed files have no mutable code (a version-only change, say), mutmut generates no
mutants, exits non-zero and writes no export. The gate reads that from mutmut's per-file
metadata (an empty `exit_code_by_key` for every changed file) and passes with a notice. A
missing export or a failed run with mutants generated still fails.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

GATES = Path(__file__).resolve().parents[2] / "ci" / "gates.toml"
# The shard count is a fixed cost model, never read from env, labels or config: one shard per
# MUTANTS_PER_SHARD mutants (below that a shard's fixed cost, setup and mutmut's own test-stats
# run, dominates), at most SHARDS_MAX.
SHARDS_MAX = 8
MUTANTS_PER_SHARD = 150
PLAN_SCHEMA = "seriatim-mutation-plan/2"
FRAGMENT_SCHEMA = "seriatim-mutation-shard/1"
HELPER = Path(__file__).resolve().with_name("mutmut_shard.py")
RUN_RE = re.compile(r"^[0-9]+\.[0-9]+$")
PACKAGES = ("node", "gateway")
EXPORT = Path("mutants") / "mutmut-cicd-stats.json"
SURVIVORS_BUDGET = 120.0  # seconds the report step may spend in all, from its own start (#324)
SURVIVORS_SCHEMA = "seriatim-mutation-survivors-shard/1"
SUMMARY_DIFFS = 40  # behavioural survivors shown in the job summary; the JSON holds them all
SUMMARY_BYTES = 256 * 1024  # UTF-8 bytes of examples the report adds to the job summary
SUMMARY_LIMIT = 1024 * 1024  # GitHub rejects a step summary over this many bytes
EXPECTED_KEYS = frozenset(
    {
        "killed",
        "survived",
        "total",
        "no_tests",
        "skipped",
        "suspicious",
        "timeout",
        "check_was_interrupted_by_user",
        "segfault",
    }
)
OUTCOMES = ("killed", "survived", "no_tests", "skipped", "suspicious", "timeout", "segfault")
ONLY_MUTATE_RE = re.compile(r"^only_mutate = \[.*\](?=\r?$)", re.M)  # a CRLF checkout keeps its \r
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
NOTHING_CHANGED = "::notice::no changed Python files under node/ or gateway/; nothing to mutate"
SCOPES = ("functions", "files")
FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
SEP = "\u01c1"  # mutmut's class separator in a method's key: x<SEP>Class<SEP>method
HUNK_RE = re.compile(rb"^@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@", re.M)
MUTANT_SUFFIX_RE = re.compile(r"__mutmut_[0-9]+$")


class GateError(Exception):
    """The gate fails; the message says why."""


def minimum_score(ref: str | None = None) -> int:
    """The lowest passing mutation score, in whole percent, from ci/gates.toml (REQ-61).

    With ``ref``, the commit's own copy is read from Git, which is the text the threshold check
    compares: a checkout filter, or a test that wrote to the file, can't change it.
    """
    try:
        if ref is None:
            data = GATES.read_bytes()
        else:
            data = subprocess.run(
                ["git", "-C", str(GATES.parents[1]), "cat-file", "blob", f"{ref}:ci/gates.toml"],
                check=True,
                capture_output=True,
            ).stdout
        # Bytes, not text mode: every reader must refuse the same files (bare CR line ends).
        value = tomllib.loads(data.decode("utf-8"))["thresholds"]["mutation"]
    except (
        OSError,
        subprocess.CalledProcessError,
        ValueError,  # bad UTF-8 or TOML, and an integer too long to convert
        KeyError,
        TypeError,
    ) as error:
        raise GateError("ci/gates.toml has no readable mutation threshold") from error
    if type(value) is not int or not 1 <= value <= 100:
        raise GateError("the mutation threshold must be a whole percentage from 1 to 100")
    return value


def score(stats: object) -> tuple[float, int]:
    """Return (score, scored mutants) for one export, or raise GateError."""
    if not isinstance(stats, dict):
        raise GateError("the export is not a JSON object")
    keys = set(stats)
    if keys != EXPECTED_KEYS:
        raise GateError(
            "unknown export format: "
            f"missing {sorted(EXPECTED_KEYS - keys)}, unexpected {sorted(keys - EXPECTED_KEYS)}"
        )
    for k, v in stats.items():
        if type(v) is not int or v < 0:
            raise GateError(f"export field {k!r} is not a non-negative integer")
    if stats["check_was_interrupted_by_user"]:
        raise GateError("the mutation run was interrupted")
    if sum(stats[k] for k in OUTCOMES) != stats["total"]:
        raise GateError(
            f"{stats['total'] - sum(stats[k] for k in OUTCOMES)} of {stats['total']} mutants "
            "were not checked"
        )
    scored = stats["total"] - stats["skipped"]
    if scored == 0:
        return 1.0, 0
    return (stats["killed"] + stats["timeout"]) / scored, scored


def score_file(path: Path) -> tuple[float, int]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise GateError(f"no export at {path}: {e.strerror}") from None
    try:
        stats = json.loads(text)
    except json.JSONDecodeError as e:
        raise GateError(f"malformed export {path}: {e.msg}") from None
    return score(stats)


def changed_files(base: str) -> list[str]:
    """Python files under the package directories that changed since base (not deleted)."""
    return sorted(_git_paths(base, "--diff-filter=d"))


def _git_diff(base: str, *args: str) -> bytes:
    if not SHA_RE.fullmatch(base):
        raise GateError("--base must be a 40-character commit SHA")
    r = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--no-textconv", *args, f"{base}...HEAD", "--"]
        + [f":(glob){p}/**/*.py" for p in PACKAGES],
        capture_output=True,
        check=False,
    )
    if r.returncode:
        raise GateError(f"git diff failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def _git_paths(base: str, *args: str) -> set[str]:
    out = _git_diff(base, "--name-only", "-z", *args)
    return {p.decode() for p in out.split(b"\0") if p}


# --- the changed-function scope (#240) ------------------------------------------------------


def added_files(base: str) -> set[str]:
    """Files the PR adds. Without rename detection, a moved or renamed file is added too:
    its mutant names change with its module path, so it counts whole."""
    return _git_paths(base, "--no-renames", "--diff-filter=A")


def _git(*args: str) -> bytes:
    r = subprocess.run(["git", *args], capture_output=True, check=False)
    if r.returncode:
        raise GateError(f"git {args[0]} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def merge_base(base: str) -> str:
    """The merge base of base and HEAD, the old side of `git diff base...HEAD`. The scope
    filter resolves it once, so its hunks and the old file it reads come from one commit."""
    if not SHA_RE.fullmatch(base):
        raise GateError("--base must be a 40-character commit SHA")
    mb = _git("merge-base", base, "HEAD").decode().strip()
    if not SHA_RE.fullmatch(mb):
        raise GateError(f"git merge-base gave no single commit for {base}")
    return mb


def base_source(mb: str, path: str) -> bytes:
    """path as it was at the merge base mb."""
    if not SHA_RE.fullmatch(mb):
        raise GateError("the merge base must be a 40-character commit SHA")
    return _git("show", f"{mb}:{path}")


def touched_lines(
    mb: str, path: str
) -> tuple[set[int], set[int], set[int], list[tuple[int, int, int, int]]]:
    """(old, new, gaps, hunks): the lines of path at the merge base mb that the diff removes or
    changes; the lines in HEAD that it adds or changes; and, for each pure insertion, the
    old line it follows. A pure deletion also touches the new lines on both sides of it;
    the old side is what maps a deletion to its own function. A gap is what maps an
    insertion that splits a function (an extracted `def` between two of its statements)
    to the function that loses its tail. hunks are git's (old start, old count, new start,
    new count), for old_line."""
    if not SHA_RE.fullmatch(mb):
        raise GateError("the merge base must be a 40-character commit SHA")
    r = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text",
         "--no-renames", "-U0", mb, "HEAD", "--", f":(literal){path}"],
        capture_output=True,
        check=False,
    )  # fmt: skip
    if r.returncode:
        raise GateError(f"git diff failed: {r.stderr.decode(errors='replace').strip()}")
    old: set[int] = set()
    new: set[int] = set()
    gaps: set[int] = set()
    hunks: list[tuple[int, int, int, int]] = []
    for m in HUNK_RE.finditer(r.stdout):
        o_start, o_n = int(m[1]), 1 if m[2] is None else int(m[2])
        start, n = int(m[3]), 1 if m[4] is None else int(m[4])
        hunks.append((o_start, o_n, start, n))
        old.update(range(o_start, o_start + o_n))
        if o_n == 0:
            gaps.add(o_start)
        new.update((start, start + 1) if n == 0 else range(start, start + n))
    return old, new, gaps, hunks


def old_line(hunks: list[tuple[int, int, int, int]], line: int) -> int | None:
    """The merge-base line that HEAD's unchanged line became, or None for a line the diff
    adds or changes. A hunk shifts every line after it by its new count less its old one;
    a pure deletion (new count 0) sits after its new start line."""
    delta = 0
    for _, o_n, start, n in hunks:
        if n and start <= line < start + n:
            return None
        if line >= start + max(n, 1):
            delta += n - o_n
    return line - delta


def function_spans(source: str | bytes, name: str) -> dict[str, list[tuple[int, int]]]:
    """mutmut's key (x_f, or x<SEP>C<SEP>m) -> the line spans, decorators included, of each
    function and method mutmut mutates: module-level functions and the methods of
    module-level classes. A name defined twice (a property's setter) has two spans.
    Pass the file's bytes, so a BOM or a coding line is honoured as Python honours it."""
    try:
        tree = ast.parse(source, filename=name)
    except SyntaxError as e:
        raise GateError(f"can't parse {name}: {e.msg} (line {e.lineno})") from None
    spans: dict[str, list[tuple[int, int]]] = {}

    def add(key: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        spans.setdefault(key, []).append((start, node.end_lineno or node.lineno))

    for node in tree.body:
        if isinstance(node, FUNCS):
            add(f"x_{node.name}", node)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, FUNCS):
                    add(f"x{SEP}{node.name}{SEP}{item.name}", item)
    return spans


def mutant_key(name: str) -> str:
    """seriatim_node.proxy.x<SEP>C<SEP>m__mutmut_3 -> x<SEP>C<SEP>m. Only the final
    __mutmut_<n> is mutmut's, so a function named f__mutmut_meta keeps its own key."""
    return MUTANT_SUFFIX_RE.sub("", name).rpartition(".")[2]


def touched(spans: dict[str, list[tuple[int, int]]], lines: set[int]) -> set[str]:
    return {k for k, ss in spans.items() if any(a <= n <= b for a, b in ss for n in lines)}


def split(spans: dict[str, list[tuple[int, int]]], gaps: set[int]) -> set[str]:
    """The functions an insertion lands inside: the old lines on both sides of the gap
    are in one span. An insertion just before or after a function leaves it whole."""
    return {k for k, ss in spans.items() if any(a <= g < b for a, b in ss for g in gaps)}


def rehomed(
    spans: dict[str, list[tuple[int, int]]],
    old_spans: dict[str, list[tuple[int, int]]],
    hunks: list[tuple[int, int, int, int]],
) -> set[str]:
    """The functions and methods holding an unchanged line that, at the merge base, lay
    outside every span of the same key: a method moved to another class or whose class
    was renamed (its key changed though its lines did not), or one whose name now also
    holds the lines of another (a class header deleted, so its methods join the class
    above, overseer F10 on #246)."""
    out: set[str] = set()
    for k, ss in spans.items():
        mine = old_spans.get(k, [])
        for a, b in ss:
            for line in range(a, b + 1):
                o = old_line(hunks, line)
                if o is not None and not any(x <= o <= y for x, y in mine):
                    out.add(k)
    return out


def in_scope(
    names: list[str], spans: dict[str, list[tuple[int, int]]], changed: set[str]
) -> list[str]:
    """The mutants of the changed functions and methods. A mutant whose key names no
    function or method of the file (module-level code, should a mutmut version mutate it)
    always counts: the filter fails toward mutating more."""
    return [m for m in names if mutant_key(m) in changed or mutant_key(m) not in spans]


def set_only_mutate(pyproject: str, patterns: list[str]) -> str:
    """Replace the single `only_mutate = [...]` line of a [tool.mutmut] section."""
    if len(ONLY_MUTATE_RE.findall(pyproject)) != 1:
        raise GateError("pyproject.toml must have exactly one `only_mutate = [...]` line")
    line = "only_mutate = " + json.dumps(patterns)
    return ONLY_MUTATE_RE.sub(lambda _: line, pyproject)


def by_package(files: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for f in files:
        pkg, _, rest = f.partition("/")
        out.setdefault(pkg, []).append(rest)
    return out


@contextmanager
def staged(pdir: Path, root: Path = Path(".")) -> Iterator[None]:
    """Copy tests/ (and contract/) into the package directory for the run, then remove them.

    mutmut runs from the package directory and copies tests/ and contract/ from there into
    mutants/, next to the mutated code. Tests are then collected and re-run for each mutant
    from one root, so their node IDs resolve. Run from outside mutants/, a node ID doesn't
    resolve, pytest exits 4, and mutmut would count every mutant as killed.
    """
    copies = [(root / d, pdir / d) for d in ("tests", "contract") if (root / d).is_dir()]
    for _, dst in copies:
        if dst.exists():
            raise GateError(f"{dst} already exists; remove it before running the gate")
    # mutmut keeps results in mutants/ and reuses them; start empty so the score is this run's.
    shutil.rmtree(pdir / "mutants", ignore_errors=True)
    try:
        for src, dst in copies:
            shutil.copytree(src, dst)
        yield
    finally:
        for _, dst in copies:
            shutil.rmtree(dst, ignore_errors=True)


def generated_mutants(pdir: Path, files: list[str]) -> int:
    """Count the mutants mutmut generated for files (relative to pdir, as by_package gives
    them), from its mutants/<file>.meta records."""
    total = 0
    for f in files:
        meta = pdir / "mutants" / f"{f}.meta"
        try:
            keys = json.loads(meta.read_text(encoding="utf-8"))["exit_code_by_key"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise GateError(f"no usable mutmut record for {f} ({type(e).__name__})") from e
        if not isinstance(keys, dict):
            raise GateError(f"unexpected mutmut record format for {f}")
        total += len(keys)
    return total


def run_package(pkg: str, files: list[str]) -> tuple[float, int]:
    pdir = Path(pkg)
    pyproject = pdir / "pyproject.toml"
    original = pyproject.read_bytes()
    pyproject.write_text(set_only_mutate(original.decode("utf-8"), files), encoding="utf-8")
    try:
        return _mutate(pkg, pdir, files)
    finally:
        pyproject.write_bytes(original)  # a local run leaves the clone as it found it


def _mutate(pkg: str, pdir: Path, files: list[str]) -> tuple[float, int]:
    print(f"mutating in {pkg}/: {', '.join(files)}", flush=True)
    with staged(pdir):
        r = subprocess.run(["uv", "run", "--frozen", "mutmut", "run"], cwd=pdir, check=False)
        if generated_mutants(pdir, files) == 0:
            return 0.0, 0  # nothing mutable: main() prints the notice
        if r.returncode:
            raise GateError(f"`mutmut run` in {pkg}/ exited {r.returncode}")
        r = subprocess.run(
            ["uv", "run", "--frozen", "mutmut", "export-cicd-stats"], cwd=pdir, check=False
        )
        if r.returncode:
            raise GateError(f"`mutmut export-cicd-stats` in {pkg}/ exited {r.returncode}")
    return score_file(pdir / EXPORT)


# --- sharded (#239) -------------------------------------------------------------------------


def _helper(pdir: Path, args: list[str], timeout: float | None = None) -> object:
    """Run mutmut_shard.py in pdir's environment; return its JSON output. With a timeout the
    whole process group is killed when it passes: `uv run` starts a child that would
    otherwise outlive the wrapper (#324, F1)."""
    proc = subprocess.Popen(
        ["uv", "run", "--frozen", "python", "-I", str(HELPER), *args],
        cwd=pdir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=timeout is not None,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if timeout is not None and hasattr(os, "killpg"):  # POSIX; CI runs the report there
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
        else:
            proc.kill()
        proc.communicate()
        raise
    if proc.returncode:
        tail = stderr.decode(errors="replace").strip().splitlines()[-1:]
        raise GateError(f"mutmut_shard.py {args[0]} in {pdir}/ exited {proc.returncode}: {tail}")
    try:
        return json.loads(stdout)
    except ValueError:
        raise GateError(f"mutmut_shard.py {args[0]} in {pdir}/ printed no JSON") from None


def mutant_names(pkg: str, files: list[str]) -> dict[str, list[str]]:
    """The mutants mutmut generates for each of files (relative to pkg/), sorted."""
    out = _helper(Path(pkg), ["names", *files])
    if not isinstance(out, dict) or sorted(out) != sorted(files):
        raise GateError(f"mutmut_shard.py names in {pkg}/ answered for other files")
    names: list[str] = []
    for f in files:
        ns = out[f]
        if not isinstance(ns, list) or not all(isinstance(n, str) and n for n in ns):
            raise GateError(f"mutmut_shard.py names in {pkg}/: bad list for {f}")
        names += ns
    if len(set(names)) != len(names):
        raise GateError(f"mutmut_shard.py names in {pkg}/: a mutant name repeats")
    return {f: sorted(out[f]) for f in files}


def shard_count(total: int) -> int:
    return min(SHARDS_MAX, math.ceil(total / MUTANTS_PER_SHARD))


def deal(names_by_pkg: dict[str, list[str]], n: int) -> list[dict[str, list[str]]]:
    """Deal every mutant round-robin into n shards, in sorted order, so each function's
    mutants (and so its test cost) spread over the shards. Each shard: package -> names."""
    flat = [(p, m) for p in sorted(names_by_pkg) for m in sorted(names_by_pkg[p])]
    shards: list[dict[str, list[str]]] = [{} for _ in range(n)]
    for i, (p, m) in enumerate(flat):
        shards[i % n].setdefault(p, []).append(m)
    return shards


def plan_hash(plan: dict[str, object]) -> str:
    text = json.dumps(plan, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def select(base: str, pkg: str, by_file: dict[str, list[str]], added: set[str]) -> list[str]:
    """The changed-function scope of one package's mutants. A file counts whole when the
    filter can't map its diff to lines safely: no hunk found for a file git says changed (a
    mode-only change, or a diff git won't print as text), a lone CR on either side, where
    Python and git count lines differently, or an old side that doesn't parse.

    A function is changed when its new span holds an added or changed line, or its old span
    held a removed or changed line (so deleting a function's last statement keeps it), or
    an insertion landed inside its old span (so extracting part of it keeps it), or one of
    its unchanged lines lay outside its key's old spans (so a method moved to another
    class, or whose class was renamed, counts though none of its own lines changed)."""
    out: list[str] = []
    mb = ""
    for f, names in by_file.items():
        path = f"{pkg}/{f}"
        if path in added:
            out += names
            continue
        raw = Path(pkg, f).read_bytes()
        mb = mb or merge_base(base)
        old_raw = base_source(mb, path)
        old, new, gaps, hunks = touched_lines(mb, path)
        lone_cr = any(b"\r" in s.replace(b"\r\n", b"") for s in (raw, old_raw))
        try:
            old_spans = None if lone_cr else function_spans(old_raw, f"{path} (merge base)")
        except GateError:
            old_spans = None
        if not (old or new) or old_spans is None:
            print(f"{path}: counted whole (its diff can't be mapped to lines)")
            out += names
            continue
        spans = function_spans(raw, path)
        changed = touched(spans, new) | touched(old_spans, old) | split(old_spans, gaps)
        changed |= rehomed(spans, old_spans, hunks)
        out += in_scope(names, spans, changed)
    return sorted(out)


def make_plan(base: str, run: str, scope: str) -> dict[str, object]:
    if not RUN_RE.fullmatch(run):
        raise GateError("--run must be <run id>.<attempt>")
    if scope not in SCOPES:
        raise GateError(f"--scope must be one of {', '.join(SCOPES)}")
    changed = changed_files(base)
    added = added_files(base) if scope == "functions" and changed else set()
    packages: dict[str, dict[str, object]] = {}
    names_by_pkg: dict[str, list[str]] = {}
    for pkg, files in by_package(changed).items():
        by_file = mutant_names(pkg, files)
        generated = sorted(m for ns in by_file.values() for m in ns)
        chosen = generated if scope == "files" else select(base, pkg, by_file, added)
        names_by_pkg[pkg] = chosen
        packages[pkg] = {"files": files, "mutants": len(chosen), "generated": generated}
    total = sum(len(v) for v in names_by_pkg.values())
    return {
        "schema": PLAN_SCHEMA,
        "base": base,
        "run": run,
        "scope": scope,
        "packages": packages,
        "shards": deal(names_by_pkg, shard_count(total)) if total else [],
    }


def load_plan(path: Path) -> dict[str, object]:
    """Read a plan and check its shape: the shards hold every planned mutant exactly once."""
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GateError(f"no usable plan at {path} ({type(e).__name__})") from None
    if not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA:
        raise GateError("the plan has an unknown format")
    packages, shards = plan.get("packages"), plan.get("shards")
    if not isinstance(packages, dict) or not isinstance(shards, list):
        raise GateError("the plan has an unknown format")
    if plan.get("scope") not in SCOPES:
        raise GateError("the plan has an unknown scope")
    if len(shards) > SHARDS_MAX or any(not isinstance(s, dict) or not s for s in shards):
        raise GateError("the plan's shards are malformed")
    for pkg in packages:
        if pkg not in PACKAGES:
            raise GateError(f"the plan names an unknown package {pkg!r}")
    # Each shard's entries before the per-package count, which iterates them (overseer F4).
    for s in shards:
        if not set(s) <= set(packages):
            raise GateError("a shard names a package the plan doesn't")
        for names in s.values():
            if not isinstance(names, list) or not names:
                raise GateError("the plan's shards are malformed")
            if not all(isinstance(m, str) and m for m in names):
                raise GateError("the plan's shards are malformed")
    for pkg, info in packages.items():
        if pkg not in PACKAGES or not isinstance(info, dict):
            raise GateError(f"the plan names an unknown package {pkg!r}")
        files, count = info.get("files"), info.get("mutants")
        if not isinstance(files, list) or not files or type(count) is not int or count < 0:
            raise GateError(f"the plan's entry for {pkg} is malformed")
        generated = info.get("generated")
        if not isinstance(generated, list) or not all(isinstance(m, str) and m for m in generated):
            raise GateError(f"the plan's entry for {pkg} is malformed")
        if len(set(generated)) != len(generated):
            raise GateError(f"the plan's entry for {pkg} is malformed")
        dealt = [m for s in shards for m in s.get(pkg, [])]
        if len(dealt) != count or len(set(dealt)) != count:
            raise GateError(f"the plan's shards don't hold {pkg}'s {count} mutants once each")
        if not set(dealt) <= set(generated):
            raise GateError(f"the plan deals {pkg} mutants mutmut doesn't generate")
        if plan["scope"] == "files" and count != len(generated):
            raise GateError(f"the plan's files scope leaves out some of {pkg}'s mutants")
    return plan


def write_plan(out: Path, base: str, run: str, scope: str, github_output: Path | None) -> int:
    plan = make_plan(base, run, scope)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(plan, indent=1, sort_keys=True), encoding="utf-8")
    shards = list(range(len(plan["shards"])))  # type: ignore[arg-type]
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as f:
            f.write(f"shards={json.dumps(shards)}\n")
    for pkg, info in plan["packages"].items():  # type: ignore[attr-defined]
        print(
            f"{pkg}/: {info['mutants']} of {len(info['generated'])} mutants in scope "
            f"({scope}) in {', '.join(info['files'])}"
        )
    print(f"plan {plan_hash(plan)[:12]}: {len(shards)} shard(s)")
    if not plan["packages"]:
        print(NOTHING_CHANGED)
    return 0


def run_shard(index: int, plan_file: Path, out: Path) -> int:
    plan = load_plan(plan_file)
    shards: list[dict[str, list[str]]] = plan["shards"]  # type: ignore[assignment]
    if not 0 <= index < len(shards):
        raise GateError(f"the plan has no shard {index}")
    counts: dict[str, dict[str, int]] = {}
    for pkg, names in sorted(shards[index].items()):
        files: list[str] = plan["packages"][pkg]["files"]  # type: ignore[index]
        generated: list[str] = plan["packages"][pkg]["generated"]  # type: ignore[index]
        counts[pkg] = shard_package(pkg, files, names, generated)
    out.parent.mkdir(parents=True, exist_ok=True)
    fragment = {
        "schema": FRAGMENT_SCHEMA,
        "plan": plan_hash(plan),
        "run": plan["run"],
        "shard": index,
        "execution": uuid.uuid4().hex,  # this execution's: a rerun's report can't pass for it
        "counts": counts,
    }
    out.write_text(json.dumps(fragment, sort_keys=True), encoding="utf-8")
    for pkg, c in counts.items():
        value, scored = score(c)
        print(f"shard {index}, {pkg}/: {value:.1%} of {scored} mutants (scored at the merge)")
    return 0


def counts_digest(counts: object) -> str:
    """Binds a survivor report to the exact counts of the attempt that it read."""
    return hashlib.sha256(json.dumps(counts, sort_keys=True).encode()).hexdigest()


def run_report(
    index: int,
    plan_file: Path,
    counts_file: Path,
    out: Path,
    budget: float = SURVIVORS_BUDGET,
    job_end: float | None = None,
) -> int:
    """The survivor report of one shard (#324), a step of its own after the shard's counts are
    written and uploaded (F1): the workflow gives it its own timeout and lets it fail, so
    nothing here can hold up the score. It lists and classifies the survivors of the packages
    whose counts say some survived, within budget seconds from now (one deadline for the
    helper processes and the classification), and writes them to out. Always returns 0."""
    if job_end is not None:  # F1: the job's own limit, less time for its uploads (epoch seconds)
        budget = min(budget, job_end - time.time())
    deadline = time.monotonic() + budget
    try:
        if budget <= 0:
            raise GateError("the job has no time left for the report")
        out.unlink(missing_ok=True)  # a file of an earlier attempt is not this run's report
        plan = load_plan(plan_file)
        shards: list[dict[str, list[str]]] = plan["shards"]  # type: ignore[assignment]
        fragment = json.loads(counts_file.read_text(encoding="utf-8"))
        if (
            not isinstance(fragment, dict)
            or fragment.get("plan") != plan_hash(plan)
            or fragment.get("shard") != index
            or not 0 <= index < len(shards)
        ):
            raise GateError("the counts file is not this shard's for this plan")
        records: list[dict[str, str]] = []
        for pkg, names in sorted(shards[index].items()):
            if not fragment["counts"][pkg]["survived"]:
                continue
            files: list[str] = plan["packages"][pkg]["files"]  # type: ignore[index]
            records += shard_survivors(Path(pkg), pkg, files, names, deadline)
        if time.monotonic() > deadline:  # F4: the last classification counts too
            raise GateError("the report's time budget is used up")
        if records:
            doc = {
                "schema": SURVIVORS_SCHEMA,
                "counts": counts_digest(fragment["counts"]),
                "execution": fragment.get("execution"),
                "plan": fragment["plan"],
                "run": fragment["run"],
                "shard": index,
                "survivors": records,
            }
            out.parent.mkdir(parents=True, exist_ok=True)
            part = out.with_name(out.name + ".part")  # not *.json: the merge never reads it
            try:
                part.write_text(json.dumps(doc, sort_keys=True), encoding="utf-8")
                if time.monotonic() > deadline:  # F5: and the writing, before publishing
                    raise GateError("the report's time budget is used up")
                os.replace(part, out)
            finally:
                part.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 - report only
        print(f"::warning::survivor report not stored ({type(e).__name__}: {e})")
    return 0


def shard_package(
    pkg: str,
    files: list[str],
    names: list[str],
    generated: list[str],
) -> dict[str, int]:
    """Run mutmut on names (this shard's mutants of pkg) and count them. generated is every
    mutant the plan saw mutmut generate for files, in scope or not: mutmut's records must
    hold exactly those."""
    pdir = Path(pkg)
    pyproject = pdir / "pyproject.toml"
    original = pyproject.read_bytes()
    pyproject.write_text(set_only_mutate(original.decode("utf-8"), files), encoding="utf-8")
    try:
        print(f"mutating {len(names)} mutants in {pkg}/", flush=True)
        with staged(pdir):
            r = subprocess.run(
                ["uv", "run", "--frozen", "mutmut", "run", *names],
                cwd=pdir,
                check=False,
            )
            if r.returncode:
                raise GateError(f"`mutmut run` in {pkg}/ exited {r.returncode}")
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                name = f.name
            try:
                with open(name, "w", encoding="utf-8") as w:
                    json.dump({"files": files, "generated": generated, "wanted": names}, w)
                counts = _helper(pdir, ["stats", name])
            finally:
                os.unlink(name)
    finally:
        pyproject.write_bytes(original)
    score(counts)  # the export's own checks: format, nothing unchecked
    if counts["total"] != len(names):  # type: ignore[index]
        raise GateError(f"{pkg}/: counts cover {counts['total']} of {len(names)} mutants")  # type: ignore[index]
    return counts  # type: ignore[return-value]


def survivor_classifier() -> object:
    """tools/ci/survivors.py, loaded by path: the gate runs isolated (`python -I`), so its own
    directory is not on sys.path."""
    spec = importlib.util.spec_from_file_location("ci_survivors", HELPER.with_name("survivors.py"))
    if spec is None or spec.loader is None:
        raise GateError("tools/ci/survivors.py can't be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _excluded_marks(expression: str) -> set[str] | None:
    """The markers a `-m` expression leaves out. Only the form the nodes use is read: terms
    `not <marker>` joined by `and`. Any other expression gives None (F7): which tests run
    can't then be read from the text, and the report abstains."""
    if not expression.strip():
        return set()
    marks: set[str] = set()
    for term in re.split(r"\s+and\s+", expression.strip()):
        m = re.fullmatch(r"not\s+(\w+)", term.strip())
        if not m:
            return None
        marks.add(m.group(1))
    return marks


def _marks(node: ast.AST) -> set[str]:
    """The pytest markers a decorator list or a `pytestmark` value names: `pytest.mark.x`,
    `mark.x`, with or without a call."""
    found: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Attribute):
            if n.value.attr == "mark":
                found.add(n.attr)
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            if n.value.id == "mark":
                found.add(n.attr)
    return found


def _names(node: ast.AST) -> set[str]:
    """The string constants under node: `request.node.add_marker("process")`."""
    return {
        n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }


def _pytestmark(body: list[ast.stmt]) -> tuple[set[str], int]:
    """The markers a module or class body applies to all its tests with `pytestmark = ...`,
    and how many statements in that body assign `pytestmark`."""
    found: set[str] = set()
    count = 0
    for node in body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AugAssign | ast.AnnAssign):
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            count += 1
            value = getattr(node, "value", None)
            found |= _marks(value) if value is not None else set()
    return found, count


def _runs_code(node: ast.FunctionDef | ast.AsyncFunctionDef, aliases: set[str]) -> bool:
    """Whether defining node runs code of its own (F3): a default value or an annotation that
    calls something, a decorator that is not a pytest marker (or a module-level name bound to
    one), or a marker's argument that calls something. Such a definition can have an effect
    (a patch applied at definition time) that survives the function's deselection."""
    a = node.args
    every = [*a.posonlyargs, *a.args, *a.kwonlyargs, *[x for x in (a.vararg, a.kwarg) if x]]
    parts: list[ast.AST] = [*a.defaults, *[d for d in a.kw_defaults if d]]
    parts += [x.annotation for x in every if x.annotation]
    if node.returns:
        parts.append(node.returns)
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and _marks(d.func):
            parts += [*d.args, *[k.value for k in d.keywords]]
        elif not (isinstance(d, ast.Attribute) and _marks(d)) and not (
            isinstance(d, ast.Name) and d.id in aliases
        ):
            parts.append(ast.Call(func=d, args=[], keywords=[]))  # any other decorator is called
    return any(isinstance(n, ast.Call) for part in parts for n in ast.walk(part))


class _Abstain(Exception):  # noqa: N818 - control flow: the text can't be read with certainty
    """The test selection can't be read from the source (F3)."""


def _selected_text(text: str, excluded: set[str], dropped: set[str] | None = None) -> str | None:
    """text without the test functions an excluded marker removes from the run: a test
    function (or one of a class) so decorated, or in a class or module whose `pytestmark`
    names one. Helpers, fixtures and import-time code stay even when marked, since the tests
    that run still call them (F3, F6): only a function named `test*` is dropped. None when a
    marker is applied some other way (`add_marker`, `pytest.param(marks=...)`) or the text
    isn't Python: which tests run can't then be read from the source. Each dropped function
    leaves a `pass`, so a class left with no test is still valid source (F4), and its name is
    added to dropped, so the caller can tell whether a kept test calls it (F3)."""
    if not excluded:
        return text
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        applied = [k.value for k in call.keywords if k.arg == "marks"]
        if isinstance(call.func, ast.Attribute) and call.func.attr == "add_marker":
            applied += call.args
        if any(_marks(v) & excluded or _names(v) & excluded for v in applied):
            return None
    aliases = {  # module-level names bound to a marker: `POSIX_ONLY = pytest.mark.skipif(...)`
        t.id
        for n in tree.body
        if isinstance(n, ast.Assign) and _marks(n.value)
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    drop: list[tuple[int, int]] = []
    assigned = 0  # the `pytestmark` assignments the walk below read

    def visit(body: list[ast.stmt], inherited: set[str], classes: tuple[str, ...] = ()) -> None:
        nonlocal assigned
        marks, count = _pytestmark(body)
        assigned += count
        if count > 1:  # a later assignment replaces an earlier one: the union would be wrong
            raise _Abstain
        here = inherited | marks
        for node in body:
            if isinstance(node, ast.ClassDef):
                own = {m for d in node.decorator_list for m in _marks(d)}
                visit(node.body, here | own, (*classes, node.name))
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                own = {m for d in node.decorator_list for m in _marks(d)}
                if node.name.startswith("test") and (here | own) & excluded:
                    if _runs_code(node, aliases):
                        raise _Abstain
                    first = min([d.lineno for d in node.decorator_list] + [node.lineno])
                    drop.append((first, node.end_lineno or node.lineno))
                    if dropped is not None:
                        dropped.update([node.name, *classes])

    try:
        visit(tree.body, set())
    except _Abstain:
        return None
    stored = sum(
        1
        for n in ast.walk(tree)
        if (isinstance(n, ast.Name) and n.id == "pytestmark" and isinstance(n.ctx, ast.Store))
        or (isinstance(n, ast.alias) and (n.asname or n.name) == "pytestmark")  # an import
    )
    if stored != assigned:  # a `pytestmark` set somewhere the walk didn't read (an `if`, a loop)
        return None
    lines = text.split("\n")
    last_end = 0
    for first, last in sorted(drop):  # a union: nothing is deleted twice, so no range shifts
        start = max(first, last_end + 1)
        if start > last:
            continue
        indent = lines[first - 1][: len(lines[first - 1]) - len(lines[first - 1].lstrip())]
        for i in range(start - 1, last):
            lines[i] = ""
        if start == first:
            lines[first - 1] = f"{indent}pass"
        last_end = last
    return "\n".join(lines)


_SELECTING = (
    "--keyword",
    "--deselect",
    "--ignore",
    "--ignore-glob",
    "--last-failed",
    "--lf",
    "--last-failed-no-failures",
    "--lfnf",
    "--failed-first",
    "--ff",
    "--new-first",
    "--nf",
    "--stepwise",
    "--sw",
    "--stepwise-skip",
    "--sw-skip",
    "--pyargs",
    "--collect-only",
    "--co",
    "--override-ini",
    "--rootdir",
    "--config-file",
    "--confcutdir",
)


def _selects(arg: str) -> bool:
    """Whether a pytest argument can change which tests run, other than `-m` (F5): `-k`, a
    deselect or ignore, the last-failed and stepwise modes, `--pyargs`, an override of the
    ini options (which can rename what a test is), the configuration file, or any abbreviation
    of those, in any attached form."""
    if arg.startswith("--"):
        name = arg.split("=", 1)[0]
        return len(name) > 2 and any(o.startswith(name) for o in _SELECTING)
    return arg.startswith("-") and any(c in arg[1:] for c in "kco")


def selected_tests(pdir: Path) -> list[str] | None:
    """The text of the tests the package's mutation run selects (#324, F5, F3): the files under
    its `pytest_add_cli_args_test_selection` paths, and the conftest.py files they load
    (those of tests/ and of each selected directory's parents), less the tests its `-m`
    expression excludes. None, which keeps the classifier's conservative fallback, if the
    package doesn't say, or if an excluded marker is applied in a way the text can't show."""
    try:
        cfg = tomllib.loads((pdir / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mutmut"]
        chosen = cfg["pytest_add_cli_args_test_selection"]
        if not chosen or not all(isinstance(c, str) for c in chosen):
            return None
        args = cfg.get("pytest_add_cli_args", [])
        files: set[Path] = set()
        for c in chosen:
            root = Path(c)
            if root.is_absolute() or ".." in root.parts or not root.exists():
                return None
            files.update(root.rglob("*.py") if root.is_dir() else [root])
            files.update(p / "conftest.py" for p in [root, *root.parents] if p.parts)
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            return None
        # F9: only a standalone -m or --markexpr is read. An attached value (-mexpr,
        # --markexpr=expr), a prefix of the long option or a cluster holding m abstains.
        if any(
            a.startswith("--mark")
            and a != "--markexpr"
            or a.startswith("-")
            and not a.startswith("--")
            and "m" in a[1:]
            and a != "-m"
            for a in args
        ):
            return None
        if any(_selects(a) for a in args):  # F5: -k, --deselect, --ignore ...: unknown selection
            return None
        expression = " ".join(
            a2
            for a1, a2 in zip(args, args[1:], strict=False)
            if a1 in ("-m", "--markexpr") and isinstance(a2, str)
        )
        excluded = _excluded_marks(expression)
        if excluded is None or sum(1 for a1 in args if a1 in ("-m", "--markexpr")) > 1:
            return None
        dropped: set[str] = set()
        texts = [
            _selected_text(f.read_text(encoding="utf-8"), excluded, dropped)
            for f in sorted(files)
            if f.is_file()
        ]
        if any(t is None for t in texts):
            return None
        kept = [t for t in texts if t]
        # F3: a deselected test that a kept one calls (or imports) still runs: its evidence
        # can't be told apart from the caller's, so the report abstains.
        if dropped and any(
            re.search(rf"(?<!class )\b{re.escape(n)}\b", t) for n in sorted(dropped) for t in kept
        ):
            return None
        return kept
    except (OSError, ValueError, KeyError, TypeError):
        return None


def shard_survivors(
    pdir: Path, pkg: str, files: list[str], wanted: list[str], deadline: float
) -> list[dict[str, str]]:
    """The surviving mutants of this shard of pkg, each with its class (#324). Report only:
    any failure, or passing the deadline (a time.monotonic() value, one for the whole report:
    the helper process is killed at it and the classification stops there), prints a warning
    and returns nothing for this package, so the score never depends on it. mutmut's records
    are still in mutants/; the package's pyproject is patched as for the run while the helper
    reads them."""
    pyproject = pdir / "pyproject.toml"
    original = pyproject.read_bytes()
    try:
        if deadline - time.monotonic() <= 0:
            raise GateError("the report's time budget is used up")
        pyproject.write_text(set_only_mutate(original.decode("utf-8"), files), encoding="utf-8")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            name = f.name
        try:  # F7: the input is removed even if writing it fails part-way
            with open(name, "w", encoding="utf-8") as w:
                json.dump({"files": files, "generated": [], "wanted": wanted}, w)
            listed = _helper(pdir, ["survivors", name], timeout=deadline - time.monotonic())
        finally:
            os.unlink(name)
        if not isinstance(listed, list):
            raise GateError("mutmut_shard.py survivors printed no list")
        classifier = survivor_classifier()
        tests = selected_tests(pdir)
        if tests is None:
            print(f"::warning::{pkg}/: no test evidence to read; platform evidence unavailable")
        out: list[dict[str, str]] = []
        for item in listed:
            if time.monotonic() > deadline:
                raise GateError("the report's time budget is used up")
            source = (pdir / item["file"]).read_text(encoding="utf-8")
            kind = classifier.classify(item["diff"], source, test_sources=tests)  # type: ignore[attr-defined]
            out.append(
                {
                    "pkg": pkg,
                    "file": item["file"],
                    "name": item["name"],
                    "class": kind,
                    "diff": item["diff"],
                }
            )
        if time.monotonic() > deadline:  # F4
            raise GateError("the report's time budget is used up")
        return out
    except Exception as e:  # noqa: BLE001 - report only
        print(f"::warning::survivor report for {pkg}/ unavailable ({type(e).__name__}: {e})")
        return []
    finally:
        pyproject.write_bytes(original)


def check_needs(needs: object, shards: int) -> None:
    """The plan job succeeded; the shard job succeeded, or was skipped for an empty plan."""
    if not isinstance(needs, dict) or set(needs) != {"mutation-plan", "mutation-shard"}:
        raise GateError("NEEDS doesn't name the plan and shard jobs")
    results = {}
    for job, v in needs.items():
        results[job] = v.get("result") if isinstance(v, dict) else None
    if results["mutation-plan"] != "success":
        raise GateError(f"the plan job's result is {results['mutation-plan']}")
    allowed = {"success"} if shards else {"skipped"}
    if results["mutation-shard"] not in allowed:
        raise GateError(f"the shard job's result is {results['mutation-shard']}")


def same_run(planned: object, current: str) -> bool:
    """The plan is this workflow run's, from this attempt or an earlier one: "re-run failed
    jobs" keeps the plan job's earlier result and artifact. The plan's hash, which names its
    attempt, still binds every shard report to that one plan."""
    if not isinstance(planned, str) or not RUN_RE.fullmatch(planned):
        return False
    if not RUN_RE.fullmatch(current):
        raise GateError("--run must be <run id>.<attempt>")
    p_id, p_attempt = planned.split(".")
    c_id, c_attempt = current.split(".")
    return p_id == c_id and int(p_attempt) <= int(c_attempt)


def merge(
    fragments: Path,
    plan_file: Path,
    run: str,
    needs: object,
    scope: str,
    survivors: list[dict[str, str]] | None = None,
    info: dict[str, object] | None = None,
    reports: Path | None = None,
) -> dict[str, tuple[float, int]]:
    """The score of each package from the shards' counts under fragments, which hold only
    those (strictly validated). The optional survivor reports are read from reports, a
    directory of their own, and never change the verdict (#400 F2)."""
    plan = load_plan(plan_file)
    if plan["scope"] != scope:
        raise GateError(f"the plan's scope is {plan['scope']}, not {scope}")
    shards: list[dict[str, list[str]]] = plan["shards"]  # type: ignore[assignment]
    check_needs(needs, len(shards))
    if not same_run(plan["run"], run):
        raise GateError(f"the plan is from run {plan['run']}, not this run ({run})")
    expected = plan_hash(plan)
    seen: dict[int, dict[str, object]] = {}
    for path in sorted(fragments.rglob("*.json")) if fragments.is_dir() else []:
        try:
            frag = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise GateError(f"unreadable shard report {path.name} ({type(e).__name__})") from None
        if not isinstance(frag, dict) or frag.get("schema") != FRAGMENT_SCHEMA:
            raise GateError(f"shard report {path.name} has an unknown format")
        if frag.get("plan") != expected or frag.get("run") != plan["run"]:
            raise GateError(f"shard report {path.name} is from another plan or run")
        k = frag.get("shard")
        if type(k) is not int or not 0 <= k < len(shards):
            raise GateError(f"shard report {path.name} names no shard of the plan")
        if k in seen:
            raise GateError(f"shard {k} reported twice")
        seen[k] = frag
    missing = sorted(set(range(len(shards))) - set(seen))
    if missing:
        raise GateError(f"no report from shard(s) {missing}")
    totals = {pkg: dict.fromkeys(EXPECTED_KEYS, 0) for pkg in plan["packages"]}  # type: ignore[attr-defined]
    for k, frag in sorted(seen.items()):
        counts = frag.get("counts")
        if not isinstance(counts, dict) or set(counts) != set(shards[k]):
            raise GateError(f"shard {k} reported other packages than planned")
        for pkg, c in counts.items():
            score(c)
            if c["total"] != len(shards[k][pkg]):
                raise GateError(
                    f"shard {k} counted {c['total']} of its {len(shards[k][pkg])} {pkg} mutants"
                )
            for key in EXPECTED_KEYS:
                totals[pkg][key] += c[key]
    if survivors is not None:
        digests = {
            k: (counts_digest(f["counts"]), str(f["execution"]))
            for k, f in seen.items()
            if isinstance(f.get("execution"), str) and f["execution"]
        }
        bad = [0]
        allowed = {
            k: {
                pkg: (frozenset(shards[k][pkg]), int(f["counts"][pkg]["survived"]))  # type: ignore[index]
                for pkg in shards[k]
            }
            for k, f in seen.items()
        }
        try:
            paths = sorted(reports.rglob("*.json")) if reports and reports.is_dir() else []
        except OSError:
            paths = []
            bad[0] += 1
        read: set[int] = set()
        for path in paths:
            got = report_survivors(path, expected, plan["run"], digests, bad, allowed, read)
            survivors.extend(got)
        if info is not None:
            info["malformed"] = int(info.get("malformed", 0)) + bad[0]  # type: ignore[call-overload]
    if info is not None:
        info["expected"] = {pkg: t["survived"] for pkg, t in totals.items()}
    results = {}
    for pkg, t in totals.items():
        if t["total"] != plan["packages"][pkg]["mutants"]:  # type: ignore[index]
            raise GateError(f"{pkg}: the shards' counts don't add up to the plan")
        results[pkg] = score(t)
    return results


SURVIVOR_KEYS = ("pkg", "file", "name", "class", "diff")


def report_survivors(
    path: Path,
    plan: str,
    run: object,
    digests: dict[int, tuple[str, str]],
    bad: list[int],
    allowed: dict[int, dict[str, tuple[frozenset[str], int]]] | None = None,
    read: set[int] | None = None,
) -> list[dict[str, str]]:
    """The well-formed records of one shard's survivor report file (#324). Report only: a file
    that is unreadable, of another plan or run, of a shard the merge has no execution for, or of
    another execution (its counts or execution token differ) is counted in bad[0] and
    left out, never a failure. With allowed (per shard and package: its planned mutant names
    and its validated survivor count), a record that isn't one of the shard's own mutants, or
    repeats one, is counted and dropped, a second report of one shard is counted and
    left out, and a package with more records than the counts say
    survived is dropped whole (F6), so one shard's surplus can't hide another's shortfall."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        k = doc.get("shard")
        if (
            doc.get("schema") != SURVIVORS_SCHEMA
            or doc.get("plan") != plan
            or doc.get("run") != run
            or type(k) is not int
            or k not in digests  # F10: only a shard whose fragment names its execution
            or digests[k] != (doc.get("counts"), doc.get("execution"))
        ):
            raise ValueError("foreign report")
        if read is not None:  # one report per shard: a second one would double the records
            if k in read:
                raise ValueError("a second report for one shard")
            read.add(k)
        good = fragment_survivors(doc.get("survivors"), bad)
        if allowed is None:
            return good
        names = allowed[k]
        kept: dict[str, dict[str, dict[str, str]]] = {}
        for r in good:
            if r["pkg"] not in names or r["name"] not in names[r["pkg"]][0]:
                bad[0] += 1
            elif r["name"] in kept.setdefault(r["pkg"], {}):
                bad[0] += 1
            else:
                kept[r["pkg"]][r["name"]] = r
        out: list[dict[str, str]] = []
        for pkg, recs in sorted(kept.items()):
            if len(recs) > names[pkg][1]:
                bad[0] += len(recs)
            else:
                out += [recs[n] for n in sorted(recs)]
        return out
    except Exception:  # noqa: BLE001 - report only: nesting past the decoder's limit too (F2)
        bad[0] += 1
        return []


def fragment_survivors(raw: object, bad: list[int] | None = None) -> list[dict[str, str]]:
    """The well-formed survivor records of one fragment (#324). A fragment from before the
    report adds none, and a malformed record is dropped and counted in bad[0]: the report
    never blocks the gate, and the merge says what it could not read."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        if bad is not None:
            bad[0] += 1
        return []
    good = [
        {k: r[k] for k in SURVIVOR_KEYS}
        for r in raw
        if isinstance(r, dict) and all(isinstance(r.get(k), str) for k in SURVIVOR_KEYS)
    ]
    if bad is not None:
        bad[0] += len(raw) - len(good)
    return good


def survivor_report(
    survivors: list[dict[str, str]],
    expected: dict[str, int] | None = None,
    malformed: int = 0,
    room: int = SUMMARY_BYTES,
) -> tuple[str, dict[str, object]]:
    """(markdown for the job summary, the JSON document): counts per class, then the
    behavioural survivors, which are the candidates for a new test (#324). Report only.
    expected is the survivors per package the validated counts hold: a package whose records
    differ in number is named as incomplete, never reported as zero. The examples take at most
    room UTF-8 bytes; the counts are always kept."""
    classifier = survivor_classifier()
    classes: tuple[str, ...] = classifier.CLASSES  # type: ignore[attr-defined]
    order = {c: i for i, c in enumerate(classes)}
    ranked = sorted(
        survivors, key=lambda r: (order.get(r["class"], len(order)), r["pkg"], r["name"])
    )
    counts = {c: sum(1 for r in ranked if r["class"] == c) for c in classes}
    unknown = sum(1 for r in ranked if r["class"] not in order)
    if unknown:
        counts["unclassified"] = unknown
    listed: dict[str, int] = {}
    for r in ranked:
        listed[r["pkg"]] = listed.get(r["pkg"], 0) + 1
    incomplete = {
        pkg: {"survived": n, "listed": listed.get(pkg, 0)}
        for pkg, n in sorted((expected or {}).items())
        if listed.get(pkg, 0) != n
    }
    no_diff = sum(1 for r in ranked if not r["diff"].strip())
    lines = ["### Mutation survivors by class (report only; the score is unchanged)", ""]
    lines += ["| class | survivors |", "| --- | ---: |"]
    lines += [f"| {c} | {n} |" for c, n in counts.items()]
    for pkg, n in incomplete.items():
        lines += [
            "",
            f"**Incomplete:** {pkg}/ has {n['survived']} survivors; the report lists "
            f"{n['listed']}. Its counts above are not complete.",
        ]
    if malformed:
        lines += ["", f"**{malformed} malformed survivor record(s) were dropped.**"]
    if no_diff:
        lines += [
            "",
            f"{no_diff} survivor(s) have no diff (mutmut could not produce one); they count as "
            f"{classes[0]}.",
        ]
    shown = [r for r in ranked if r["class"] == classes[0]]
    taken = 0
    used = 0
    blocks: list[list[str]] = []
    for r in shown[:SUMMARY_DIFFS]:
        run = max((len(m) for m in re.findall(r"~+", r["diff"])), default=0)
        fence = "~" * max(4, run + 1)  # longer than any run in the diff: it can't close early
        block = ["", f"`{r['name']}`", "", f"{fence}diff", r["diff"], fence]
        size = len("\n".join(block).encode("utf-8")) + 1
        if used + size > room:
            break
        blocks.append(block)
        used += size
        taken += 1
    if shown:
        lines += ["", f"#### {classes[0]} survivors (showing {taken} of {len(shown)})"]
        if taken < len(shown):
            lines += ["", "The other diffs are in the `mutation-survivors` artifact."]
        for block in blocks:
            lines += block
    doc: dict[str, object] = {
        "schema": "seriatim-mutation-survivors/1",
        "counts": counts,
        "survivors": ranked,
        "incomplete": incomplete,
        "malformed": malformed,
        "diff_unavailable": no_diff,
    }
    return "\n".join(lines) + "\n", doc


def write_survivor_report(
    survivors: list[dict[str, str]],
    summary: Path | None,
    json_out: Path | None,
    expected: dict[str, int] | None = None,
    malformed: int = 0,
) -> None:
    """Write the report where asked, each output on its own (F3). Report only: no failure here
    changes the gate's result."""
    if summary is None and json_out is None:
        return
    try:
        used = _summary_size(summary)
        room = max(0, min(SUMMARY_BYTES, SUMMARY_LIMIT - (used or 0) - 64 * 1024))
        text, doc = survivor_report(survivors, expected, malformed, room)
    except Exception as e:  # noqa: BLE001 - report only
        print(f"::warning::survivor report not built ({type(e).__name__}: {e})")
        return
    if summary is not None:
        try:
            _append_summary(summary, text)
        except Exception as e:  # noqa: BLE001 - report only
            print(f"::warning::survivor report summary not written ({type(e).__name__}: {e})")
    if json_out is not None:
        try:
            json_out.parent.mkdir(parents=True, exist_ok=True)
            part = json_out.with_name(json_out.name + ".part")  # F8: the final name is whole
            try:
                part.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
                os.replace(part, json_out)
            finally:
                part.unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001 - report only
            print(f"::warning::survivor report JSON not written ({type(e).__name__}: {e})")


def _summary_size(summary: Path | None) -> int | None:
    """The step summary's size now; None for no summary, or when it can't be read (the
    summary is then left alone, and the JSON is still written: F2)."""
    if summary is None:
        return None
    try:
        return summary.stat().st_size if summary.exists() else 0
    except OSError:
        return SUMMARY_LIMIT


def _append_summary(summary: Path, text: str) -> None:
    """Append text to the summary only if all of it fits under GitHub's limit, after a
    newline if the file's last line has none (F6); otherwise leave the summary as it is."""
    size = summary.stat().st_size if summary.exists() else 0
    lead = ""
    if size:
        with summary.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            lead = "" if f.read(1) == b"\n" else "\n"
    add = (lead + text).encode("utf-8")
    if size + len(add) > SUMMARY_LIMIT:
        print("::warning::survivor report summary left out: the step summary has no room for it")
        return
    with summary.open("ab") as f:
        f.write(add)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--score", type=Path, help="score this export file only")
    g.add_argument("--plan", type=Path, help="write the shard plan here (with --base, --run)")
    g.add_argument("--shard", type=int, help="run this shard of --plan-file, report to --out")
    g.add_argument("--merge", type=Path, help="merge the shard reports under this directory")
    g.add_argument(
        "--shard-report", type=int, help="list and classify shard k's survivors, to --out"
    )
    ap.add_argument("--base", help="the commit to diff against")
    ap.add_argument("--run", help="this workflow run, as <run id>.<attempt>")
    ap.add_argument("--plan-file", type=Path)
    ap.add_argument("--gates-ref", help="read ci/gates.toml from this commit (CI)")
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--job-end", type=float, help="epoch seconds the report must end by (--shard-report)"
    )
    ap.add_argument("--counts-file", type=Path, help="the shard's counts (--shard-report)")
    ap.add_argument("--github-output", type=Path)
    ap.add_argument("--scope", choices=SCOPES, help="functions (pull requests) or files")
    ap.add_argument("--summary", type=Path, help="append the survivor report here (--merge)")
    ap.add_argument("--survivors-in", type=Path, help="the optional survivor reports (--merge)")
    ap.add_argument("--survivors-out", type=Path, help="write the survivor JSON here (--merge)")
    a = ap.parse_args(argv)
    try:
        if a.plan:
            if not a.base or not a.run or not a.scope:
                raise GateError("--plan needs --base, --run and --scope")
            return write_plan(a.plan, a.base, a.run, a.scope, a.github_output)
        if a.shard is not None:
            if not a.plan_file or not a.out:
                raise GateError("--shard needs --plan-file and --out")
            return run_shard(a.shard, a.plan_file, a.out)
        if a.shard_report is not None:
            if not a.plan_file or not a.out or not a.counts_file:
                raise GateError("--shard-report needs --plan-file, --counts-file and --out")
            return run_report(a.shard_report, a.plan_file, a.counts_file, a.out, job_end=a.job_end)
        if a.merge:
            if not a.plan_file or not a.run or not a.scope:
                raise GateError("--merge needs --plan-file, --run and --scope")
            try:
                needs = json.loads(os.environ.get("NEEDS", ""))
            except ValueError:
                raise GateError("NEEDS is not the jobs' results as JSON") from None
            reporting = any(x is not None for x in (a.summary, a.survivors_in, a.survivors_out))
            found: list[dict[str, str]] = []
            info: dict[str, object] = {}
            results = merge(
                a.merge,
                a.plan_file,
                a.run,
                needs,
                a.scope,
                found if reporting else None,  # the score alone reads no report
                info,
                a.survivors_in,
            )
            if results and reporting:
                write_survivor_report(
                    found,
                    a.summary,
                    a.survivors_out,
                    info.get("expected"),  # type: ignore[arg-type]
                    int(info.get("malformed", 0)),  # type: ignore[call-overload]
                )
            if not results:
                print(NOTHING_CHANGED)
                return 0
        elif a.score:
            if a.base:  # as the one-machine CLI does (overseer F5)
                raise GateError("give --score or --base, not both")
            results = {str(a.score): score_file(a.score)}
        elif a.base:
            files = changed_files(a.base)
            if not files:
                print(NOTHING_CHANGED)
                return 0
            results = {pkg: run_package(pkg, fs) for pkg, fs in by_package(files).items()}
        else:
            raise GateError("give --base, --score, --plan, --shard or --merge")
    except GateError as e:
        print(f"::error::mutation gate: {e}")
        return 1
    try:
        minimum = minimum_score(a.gates_ref)
    except GateError as e:
        print(f"::error::mutation gate: {e}")
        return 1
    threshold = minimum / 100
    ok = True
    for name, (value, scored) in results.items():
        if scored == 0:
            print(f"::notice::{name}: no mutants to score (none in scope, or every one skipped)")
            continue
        verdict = "ok" if value >= threshold else f"below {minimum} %"
        print(f"{name}: mutation score {value:.1%} of {scored} mutants ({verdict})")
        ok = ok and value >= threshold
    if not ok:
        print(f"::error::mutation score below {minimum} % (SPEC REQ-61)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
