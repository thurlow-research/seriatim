"""Tests for the survivor collector of the mutkill experiment (#335; experiments/mutkill)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILE = "seriatim_node/proxy.py"
PYPROJECT = '[tool.mutmut]\nonly_mutate = ["seriatim_node/*"]\n'


def load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load("mutkill_collect", "experiments/mutkill/collect.py")


def git(tree: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    command = ("git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t", *args)
    done = subprocess.run(command, env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tree"
    (root / "node").mkdir(parents=True)
    (root / "node" / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (root / ".gitignore").write_text("mutants/\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "tree")
    monkeypatch.chdir(root)
    return root


@contextmanager
def staged(_pdir: Path) -> Iterator[None]:
    yield


GATE = SimpleNamespace(
    HELPER=Path("helper.py"),
    staged=staged,
    set_only_mutate=lambda text, files: text + f"# only {files}\n",
)


class Mutmut:
    """Stands in for both child processes: the mutation run and the survivor listing."""

    def __init__(self, codes: dict[str, int | None], diffs: dict[str, str]) -> None:
        self.codes = codes
        self.diffs = diffs
        self.configured = ""
        self.environment: dict[str, str] = {}
        self.during_run: Callable[[], None] = lambda: None

    def __call__(self, command: list[str], cwd: Path, **options: Any) -> Any:
        if command[-1] == "run":
            self.environment = options["env"]
            self.during_run()
            self.configured = (cwd / "pyproject.toml").read_text(encoding="utf-8")
            meta = cwd / "mutants" / f"{FILE}.meta"
            meta.parent.mkdir(parents=True)
            meta.write_text(json.dumps({"exit_code_by_key": self.codes}), encoding="utf-8")
            return SimpleNamespace()
        listed = [{"name": n, "file": FILE, "diff": d} for n, d in self.diffs.items()]
        return SimpleNamespace(stdout=json.dumps(listed).encode())


def test_it_writes_the_survivors_and_the_commit(tree: Path, tmp_path: Path) -> None:
    mutmut = Mutmut({"b": 0, "a": 0, "c": 1}, {"b": "-x\n+y", "a": "-1\n+2"})
    out = tmp_path / "out"
    doc = collector.collect(tree, out, ["proxy"], GATE, mutmut)
    written = [json.loads(p.read_text()) for p in sorted((out / "survivors").iterdir())]
    assert written == [{"name": "a", "diff": "-1\n+2"}, {"name": "b", "diff": "-x\n+y"}]
    assert json.loads((out / "run.json").read_text()) == doc
    assert doc["commit"] == git(tree, "rev-parse", "HEAD")
    assert doc["modules"] == {
        "proxy": {"mutants": 3, "survivors": 2, "exit_codes": {"0": 2, "1": 1}}
    }
    assert FILE in mutmut.configured
    assert (tree / "node" / "pyproject.toml").read_text(encoding="utf-8") == PYPROJECT


def test_the_run_is_made_as_ci_makes_it(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "false")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    mutmut = Mutmut({"a": 1}, {})
    collector.collect(tree, tmp_path / "out", ["proxy"], GATE, mutmut)
    assert mutmut.environment["CI"] == "true"
    assert "PYTEST_ADDOPTS" not in mutmut.environment


def test_a_commit_made_during_the_run_is_refused(tree: Path, tmp_path: Path) -> None:
    mutmut = Mutmut({"a": 1}, {})

    def commit() -> None:
        git(tree, "commit", "-q", "--allow-empty", "-m", "moved")

    mutmut.during_run = commit
    with pytest.raises(ValueError):
        collector.collect(tree, tmp_path / "out", ["proxy"], GATE, mutmut)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("change", ["edited", "untracked"])
def test_a_checkout_with_changes_is_refused(tree: Path, tmp_path: Path, change: str) -> None:
    name = "node/pyproject.toml" if change == "edited" else "node/extra.py"
    (tree / name).write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        collector.collect(tree, tmp_path / "out", ["proxy"], GATE, Mutmut({}, {}))
    assert not (tmp_path / "out").exists()


def test_an_output_directory_in_the_checkout_is_refused(tree: Path) -> None:
    with pytest.raises(ValueError):
        collector.collect(tree, tree / "out", ["proxy"], GATE, Mutmut({}, {}))
    assert not (tree / "out").exists()


def test_an_output_directory_with_files_is_refused(tree: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "old.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        collector.collect(tree, tmp_path / "out", ["proxy"], GATE, Mutmut({}, {}))


@pytest.mark.parametrize(
    ("codes", "diffs"),
    [({"a": 0, "b": None}, {"a": "-1\n+2"}), ({"a": 0}, {"a": ""})],
    ids=["a mutant never ran", "a survivor has no diff"],
)
def test_an_incomplete_run_writes_nothing(
    tree: Path, tmp_path: Path, codes: dict[str, int | None], diffs: dict[str, str]
) -> None:
    out = tmp_path / "out"
    with pytest.raises(ValueError):
        collector.collect(tree, out, ["proxy"], GATE, Mutmut(codes, diffs))
    assert not (out / "run.json").exists()
    assert (tree / "node" / "pyproject.toml").read_text(encoding="utf-8") == PYPROJECT
