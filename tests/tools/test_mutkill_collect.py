"""Tests for the survivor collector of the mutkill experiment (#335; experiments/mutkill)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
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
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "node").mkdir(parents=True)
    (root / "node" / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_kept.py").write_text("\n", encoding="utf-8")
    (root / ".gitignore").write_text("mutants/\ntest_local.py\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "tree")
    return root


@contextmanager
def staged(_pdir: Path) -> Iterator[None]:
    yield


def gate_of(_tree: Path) -> Any:
    return SimpleNamespace(
        HELPER=Path("helper.py"),
        staged=staged,
        set_only_mutate=lambda text, files: text + f"# only {files}\n",
    )


class Mutmut:
    """Stands in for the child processes: the sync, the mutation run and the survivor listing."""

    def __init__(self, codes: dict[str, int | None], diffs: dict[str, str]) -> None:
        self.codes = codes
        self.diffs = diffs
        self.configured = ""
        self.environment: dict[str, str] = {}
        self.environments: list[dict[str, str]] = []
        self.during_run: Callable[[], None] = lambda: None
        self.synced: list[Path] = []

    def __call__(self, command: list[str], cwd: Path, **options: Any) -> Any:
        self.environments.append(options["env"])
        if command[:2] == ["uv", "sync"]:
            self.synced.append(cwd)
            return SimpleNamespace()
        if command[-1] == "run":
            assert self.synced == [Path.cwd()], "the clone has no dev tools until it is synced"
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
    doc = collector.collect(tree, out, ["proxy"], gate_of, mutmut)
    written = [json.loads(p.read_text()) for p in sorted((out / "survivors").iterdir())]
    assert written == [{"name": "a", "diff": "-1\n+2"}, {"name": "b", "diff": "-x\n+y"}]
    assert json.loads((out / "run.json").read_text()) == doc
    assert doc["commit"] == git(tree, "rev-parse", "HEAD")
    assert doc["modules"] == {
        "proxy": {"mutants": 3, "survivors": 2, "exit_codes": {"0": 2, "1": 1}}
    }
    assert FILE in mutmut.configured
    assert not list(tmp_path.glob(".out.*"))
    assert (tree / "node" / "pyproject.toml").read_text(encoding="utf-8") == PYPROJECT


def test_the_run_is_made_as_ci_makes_it(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CI", "false")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    mutmut = Mutmut({"a": 1}, {})
    collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, mutmut)
    assert mutmut.environment["CI"] == "true"
    assert "PYTEST_ADDOPTS" not in mutmut.environment


@pytest.mark.parametrize(
    "name", ["UV_PROJECT_ENVIRONMENT", "UV_PROJECT", "UV_WORKING_DIR", "VIRTUAL_ENV", "UV_ACTIVE"]
)
def test_no_child_is_pointed_outside_the_clone(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, str(tmp_path / "elsewhere"))
    mutmut = Mutmut({"a": 0}, {"a": "-1\n+2"})
    collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, mutmut)
    assert len(mutmut.environments) == 3  # the sync, the run and the listing
    assert not [env for env in mutmut.environments if name in env]


def test_a_temp_directory_reached_by_a_link(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "link"))
    mutmut = Mutmut({"a": 1}, {})
    collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, mutmut)
    assert mutmut.synced == [mutmut.synced[0].resolve()]


def test_the_run_sees_only_what_the_commit_holds(tree: Path, tmp_path: Path) -> None:
    (tree / "tests" / "test_local.py").write_text("\n", encoding="utf-8")
    mutmut = Mutmut({"a": 1}, {})
    seen: list[list[str]] = []
    mutmut.during_run = lambda: seen.append(sorted(p.name for p in Path("tests").iterdir()))
    collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, mutmut)
    assert seen == [["test_kept.py"]]


def test_the_checkout_can_change_during_the_run(tree: Path, tmp_path: Path) -> None:
    before = git(tree, "rev-parse", "HEAD")
    edited = PYPROJECT + "# edited\n"
    mutmut = Mutmut({"a": 1}, {})

    def work_on() -> None:
        git(tree, "commit", "-q", "--allow-empty", "-m", "moved")
        (tree / "node" / "pyproject.toml").write_text(edited, encoding="utf-8")

    mutmut.during_run = work_on
    doc = collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, mutmut)
    assert doc["commit"] == before
    assert (tree / "node" / "pyproject.toml").read_text(encoding="utf-8") == edited


@pytest.mark.parametrize("failing", ["00001.json", "run.json"])
def test_a_failed_write_publishes_nothing(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    write = Path.write_text

    def full(path: Path, *args: Any, **kwargs: Any) -> int:
        if path.name == failing:
            raise OSError("no space left on device")
        return write(path, *args, **kwargs)

    out = tmp_path / "out"
    mutmut = Mutmut({"a": 0, "b": 0}, {"a": "-1\n+2", "b": "-x\n+y"})
    with monkeypatch.context() as patched:
        patched.setattr(Path, "write_text", full)
        with pytest.raises(OSError):
            collector.collect(tree, out, ["proxy"], gate_of, mutmut)
    assert not out.exists()
    assert not list(tmp_path.glob(".out.*"))
    collector.collect(tree, out, ["proxy"], gate_of, Mutmut(mutmut.codes, mutmut.diffs))
    assert (out / "run.json").exists()


def test_an_empty_output_directory_is_used(tree: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, Mutmut({"a": 1}, {}))
    assert (tmp_path / "out" / "run.json").exists()


@pytest.mark.parametrize("change", ["edited", "untracked"])
def test_a_checkout_with_changes_is_refused(tree: Path, tmp_path: Path, change: str) -> None:
    name = "node/pyproject.toml" if change == "edited" else "node/extra.py"
    (tree / name).write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, Mutmut({}, {}))
    assert not (tmp_path / "out").exists()


def test_an_output_directory_in_the_checkout_is_refused(tree: Path) -> None:
    with pytest.raises(ValueError):
        collector.collect(tree, tree / "out", ["proxy"], gate_of, Mutmut({}, {}))
    assert not (tree / "out").exists()


def test_an_output_directory_with_files_is_refused(tree: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "old.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        collector.collect(tree, tmp_path / "out", ["proxy"], gate_of, Mutmut({}, {}))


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
        collector.collect(tree, out, ["proxy"], gate_of, Mutmut(codes, diffs))
    assert not (out / "run.json").exists()
    assert (tree / "node" / "pyproject.toml").read_text(encoding="utf-8") == PYPROJECT
