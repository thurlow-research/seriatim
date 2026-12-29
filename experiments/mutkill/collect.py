"""Make the mutants of the sampled modules and export the survivors (#335; README.md, "Sample").

    collect.py --root <clean checkout> <out-dir>

``<checkout>`` must have no uncommitted change.  mutmut runs through the mutation gate's own tools
(``tools/ci``) in a disposable clone of its commit, so ignored local files can't change the
survivors and the run never writes to the checkout.  ``<out-dir>`` must be new or empty, and
outside the checkout.  It appears only when it holds the whole of:

* ``survivors/<n>.json``: one ``{"name": ..., "diff": ...}`` per surviving mutant, the input of
  ``sample.py``;
* ``run.json``: the commit, and how many mutants each module has and how each one ended.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

PACKAGE = "node"

# Settings of the caller's shell that would point uv at a project or environment outside the
# clone, where its sync could add and remove packages; and pytest options the gate doesn't have.
NOT_INHERITED = (
    "PYTEST_ADDOPTS",
    "UV_ACTIVE",
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_WORKING_DIR",
    "UV_WORKING_DIRECTORY",
    "VIRTUAL_ENV",
)


def child_env() -> dict[str, str]:
    """The environment of every child process: CI's timing bounds (tests/node/harness.py)."""
    env = {k: v for k, v in os.environ.items() if k not in NOT_INHERITED}
    return {**env, "CI": "true"}


def _load(path: Path) -> Any:
    name = f"mutkill_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    command = ("git", "-C", str(root), *args)
    return subprocess.run(command, env=env, check=True, capture_output=True, text=True).stdout


def clean_commit(root: Path) -> str:
    """The checkout's commit, refused if the checkout has a change the commit does not hold."""
    changed = _git(root, "status", "--porcelain", "--untracked-files=all")
    if changed:
        raise ValueError(f"the checkout has uncommitted changes:\n{changed}")
    return _git(root, "rev-parse", "--verify", "HEAD").strip()


def exit_codes(pdir: Path, files: Sequence[str]) -> dict[str, dict[str, int]]:
    """mutmut's exit code of every mutant, by file.  A mutant that never ran is refused."""
    found: dict[str, dict[str, int]] = {}
    for f in files:
        meta = pdir / "mutants" / f"{f}.meta"
        codes = json.loads(meta.read_text(encoding="utf-8"))["exit_code_by_key"]
        unrun = sorted(n for n, c in codes.items() if c is None)
        if unrun:
            raise ValueError(f"{len(unrun)} mutant(s) of {f} never ran, e.g. {unrun[0]}")
        found[f] = codes
    return found


def survivor_files(listed: Sequence[dict[str, str]], out: Path) -> None:
    """One file per survivor.  A survivor mutmut could give no diff for is refused."""
    blank = sorted(s["name"] for s in listed if not s["diff"].strip())
    if blank:
        raise ValueError(f"no diff for {len(blank)} survivor(s), e.g. {blank[0]}")
    out.mkdir(parents=True)
    for number, survivor in enumerate(sorted(listed, key=lambda s: s["name"])):
        doc = {"name": survivor["name"], "diff": survivor["diff"]}
        (out / f"{number:05d}.json").write_text(json.dumps(doc) + "\n", encoding="utf-8")


def load_gate(tree: Path) -> Any:
    """The mutation gate of ``tree``: its helpers are then that tree's too."""
    return _load(tree / "tools" / "ci" / "mutation.py")


def collect(
    root: Path,
    out: Path,
    modules: Sequence[str],
    gate_of: Callable[[Path], Any] = load_gate,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Run mutmut over ``modules`` of ``root``'s commit and write the survivors.

    ``gate_of`` gives the mutation gate of a tree and ``run`` starts the child processes.
    """
    root, out = root.resolve(), out.resolve()
    commit = clean_commit(root)
    if out.is_relative_to(root):
        raise ValueError(f"{out} is inside the checkout")
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"{out} is not empty")
    files = [f"seriatim_node/{m}.py" for m in modules]
    with tempfile.TemporaryDirectory() as scratch:
        # Resolved, as the working directory is: macOS reaches its temp directory by a link.
        tree = Path(scratch).resolve() / "tree"
        _git(root, "clone", "--quiet", "--no-checkout", str(root), str(tree))
        _git(tree, "checkout", "--quiet", "--detach", commit)
        # A new clone has no environment: install the dev tools (mutmut, pytest) as CI does.
        run(["uv", "sync", "--locked"], cwd=tree, check=True, env=child_env())
        # The gate's paths are relative to the tree it runs in.
        with contextlib.chdir(tree):
            codes, listed = _mutate(files, gate_of(tree), run)
    doc = {
        "commit": commit,
        "modules": {
            m: {
                "mutants": len(codes[f]),
                "survivors": sum(s["file"] == f for s in listed),
                "exit_codes": {str(c): n for c, n in sorted(Counter(codes[f].values()).items())},
            }
            for m, f in zip(modules, files, strict=True)
        },
    }
    publish(out, listed, doc)
    return doc


def publish(out: Path, listed: Sequence[dict[str, str]], doc: dict[str, Any]) -> None:
    """Write the export beside ``out`` and move it there whole, so a partial one is never seen."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=f".{out.name}.") as beside:
        export = Path(beside) / "export"
        export.mkdir()
        survivor_files(listed, export / "survivors")
        (export / "run.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
        if out.exists():
            out.rmdir()
        export.rename(out)


def _mutate(
    files: list[str], gate: Any, run: Callable[..., Any]
) -> tuple[dict[str, dict[str, int]], list[dict[str, str]]]:
    pdir = Path(PACKAGE)
    pyproject = pdir / "pyproject.toml"
    configured = gate.set_only_mutate(pyproject.read_text(encoding="utf-8"), files)
    pyproject.write_text(configured, encoding="utf-8")
    with gate.staged(pdir):
        command = ["uv", "run", "--frozen", "mutmut", "run"]
        run(command, cwd=pdir, check=True, env=child_env())
        codes = exit_codes(pdir, files)
        return codes, _survivors(pdir, files, codes, gate, run)


def _survivors(
    pdir: Path,
    files: list[str],
    codes: dict[str, dict[str, int]],
    gate: Any,
    run: Callable[..., Any],
) -> list[dict[str, str]]:
    wanted = [name for f in files for name in codes[f]]
    with tempfile.TemporaryDirectory() as scratch:
        shard = Path(scratch) / "shard.json"
        shard.write_text(
            json.dumps({"files": files, "generated": [], "wanted": wanted}), encoding="utf-8"
        )
        command = ["uv", "run", "--frozen", "python", "-I", str(gate.HELPER), "survivors"]
        command = [*command, str(shard)]
        done = run(command, cwd=pdir, check=True, capture_output=True, env=child_env())
    listed: list[dict[str, str]] = json.loads(done.stdout)
    return listed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    modules = _load(Path(__file__).resolve().parent / "sample.py").MODULES
    doc = collect(args.root, args.out, modules)
    for module, found in doc["modules"].items():
        print(f"{module}: {found['survivors']} survivors of {found['mutants']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
