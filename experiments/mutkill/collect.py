"""Make the mutants of the sampled modules and export the survivors (#335; README.md, "Sample").

    collect.py --root <clean checkout> <out-dir>

``<checkout>`` must have no uncommitted change, so that the commit it records is the source the
mutants are made from.  mutmut runs through the mutation gate's own tools (``tools/ci``), in the
checkout.  ``<out-dir>`` must be new or empty, and outside the checkout.  It receives:

* ``survivors/<n>.json``: one ``{"name": ..., "diff": ...}`` per surviving mutant, the input of
  ``sample.py``;
* ``run.json``: the commit, and how many mutants each module has and how each one ended.
"""

from __future__ import annotations

import argparse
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


def collect(
    root: Path,
    out: Path,
    modules: Sequence[str],
    gate: Any,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, Any]:
    """Run mutmut over ``modules`` and write the survivors.

    ``gate`` is ``tools/ci/mutation.py`` and ``run`` starts the two child processes.  The working
    directory must be ``root``: the gate's paths are relative to it.
    """
    commit = clean_commit(root)
    if out.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{out} is inside the checkout")
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"{out} is not empty")
    pdir = Path(PACKAGE)
    files = [f"seriatim_node/{m}.py" for m in modules]
    pyproject = pdir / "pyproject.toml"
    original = pyproject.read_bytes()
    try:
        pyproject.write_text(
            gate.set_only_mutate(original.decode("utf-8"), files), encoding="utf-8"
        )
        with gate.staged(pdir):
            command = ["uv", "run", "--frozen", "mutmut", "run"]
            # As the gate runs it: CI's timing bounds (tests/node/harness.py), and no extra
            # pytest options from the shell.
            env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
            run(command, cwd=pdir, check=True, env={**env, "CI": "true"})
            codes = exit_codes(pdir, files)
            listed = _survivors(pdir, files, codes, gate, run)
    finally:
        pyproject.write_bytes(original)
    if clean_commit(root) != commit:
        raise ValueError("the checkout's commit changed during the run")
    out.mkdir(parents=True, exist_ok=True)
    survivor_files(listed, out / "survivors")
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
    (out / "run.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return doc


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
        done = run([*command, str(shard)], cwd=pdir, check=True, capture_output=True)
    listed: list[dict[str, str]] = json.loads(done.stdout)
    return listed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    root, out = args.root.resolve(), args.out.resolve()
    gate = _load(root / "tools" / "ci" / "mutation.py")
    modules = _load(Path(__file__).resolve().parent / "sample.py").MODULES
    os.chdir(root)
    doc = collect(root, out, modules, gate)
    for module, found in doc["modules"].items():
        print(f"{module}: {found['survivors']} survivors of {found['mutants']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
