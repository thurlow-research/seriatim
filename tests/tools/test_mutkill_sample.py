"""Tests for the sampler of the mutkill experiment (#335; experiments/mutkill)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from difflib import unified_diff
from pathlib import Path
from typing import Any

import libcst
import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name: str, path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sample = load("mutkill_sample", "experiments/mutkill/sample.py")


def mutants(count: int) -> list[Any]:
    return [sample.Mutant(f"seriatim_node.proxy.x_f__mutmut_{i}", "") for i in range(count)]


def behavioural(_mutant: Any) -> str:
    return "behavioural"


def test_the_order_depends_on_the_seed_and_not_on_the_input_order() -> None:
    names = [m.name for m in mutants(20)]
    assert sample.order(names) == sample.order(names[::-1])
    assert sample.order(names) != sample.order(names, seed=1)
    assert sorted(sample.order(names)) == sorted(names)


def test_draw_takes_the_first_in_order_up_to_the_size() -> None:
    drawn = sample.draw(mutants(10), behavioural, {}, size=4)
    assert drawn.taken == sample.order([m.name for m in mutants(10)])[:4]
    assert drawn.set_aside == []


def test_draw_takes_all_when_there_are_too_few() -> None:
    assert len(sample.draw(mutants(3), behavioural, {}).taken) == 3


def test_the_next_in_order_replaces_one_set_aside_by_hand() -> None:
    ranked = sample.order([m.name for m in mutants(10)])
    reason = "equivalent: x"
    drawn = sample.draw(mutants(10), behavioural, {ranked[1]: reason}, size=3)
    assert drawn.taken == [ranked[0], ranked[2], ranked[3]]
    assert drawn.set_aside == [(ranked[1], reason)]


def test_a_mutant_the_classifier_rules_out_is_replaced() -> None:
    kind = "message-only"
    ranked = sample.order([m.name for m in mutants(5)])

    def classify(mutant: Any) -> str:
        return kind if mutant.name == ranked[0] else "behavioural"

    drawn = sample.draw(mutants(5), classify, {}, size=2)
    assert drawn.taken == ranked[1:3]
    assert drawn.set_aside == [(ranked[0], kind)]


@pytest.mark.parametrize(
    "name", ["seriatim_node.gate.x_f__mutmut_1", "other.proxy.x_f__mutmut_1", "proxy"]
)
def test_a_mutant_outside_the_modules_is_refused(name: str) -> None:
    with pytest.raises(ValueError):
        sample.draw([sample.Mutant(name, "")], behavioural, {})


def test_a_mutant_listed_twice_is_refused() -> None:
    with pytest.raises(ValueError):
        sample.draw(mutants(2) + mutants(1), behavioural, {})


@pytest.mark.parametrize(
    "aside",
    [
        {"seriatim_node.proxy.x_typo__mutmut_1": "equivalent"},
        {mutants(1)[0].name: "  "},
        {mutants(1)[0].name: None},
    ],
)
def test_a_set_aside_entry_needs_a_known_name_and_a_reason(aside: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        sample.draw(mutants(2), behavioural, aside)


SOURCE = (
    "def g(n):\n    return 1\n\n\n"
    '# about f\ndef f(n):\n    if n < 0:\n        raise ValueError("negative")\n    return n + 1\n'
    "\n\n"
    'class C:\n    def h(self):\n        a = "\u2028"\n        return 2\n'
)


def git(root: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    command = ("git", "-C", str(root), *who, *args)
    # GIT_DIR, GIT_INDEX_FILE and the like override `-C`: the caller's must not reach the fixture.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(command, check=True, capture_output=True, text=True, env=env)
    return done.stdout.strip()


def tree(root: Path) -> tuple[Path, str]:
    """A repository whose one commit holds SOURCE as the proxy module."""
    (root / "node" / "seriatim_node").mkdir(parents=True)
    (root / "node" / "seriatim_node" / "proxy.py").write_text(SOURCE, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "sources")
    return root, git(root, "rev-parse", "HEAD")


def test_the_fixture_ignores_the_callers_git_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    callers = tmp_path / "callers"
    callers.mkdir()
    git(callers, "init", "-q")
    index = tmp_path / "callers-index"
    monkeypatch.setenv("GIT_DIR", str(callers / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(callers))
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    root, _ = tree(tmp_path / "fixture")
    assert (root / ".git").is_dir()
    assert not index.exists()
    assert git(callers, "rev-list", "--all") == ""


def survivor_files(directory: Path, diffs: dict[str, str]) -> Path:
    directory.mkdir()
    for index, (key, diff) in enumerate(diffs.items()):
        doc = {"name": f"seriatim_node.proxy.{key}__mutmut_1", "diff": diff}
        (directory / f"{index}.json").write_text(json.dumps(doc), encoding="utf-8")
    return directory


MESSAGE = (
    '@@ -4 +4 @@\n-        raise ValueError("negative")\n'
    '+        raise ValueError("XXnegativeXX")\n'
)
VALUE = "@@ -5 +5 @@\n-    return n + 1\n+    return n - 1\n"


def test_main_writes_the_sample_using_the_survivor_classes(tmp_path: Path) -> None:
    root, commit = tree(tmp_path / "tree")
    survivors = survivor_files(tmp_path / "survivors", {"x_f": VALUE, "x_g": MESSAGE})
    (survivors / "1.json").write_text(
        json.dumps({"name": "seriatim_node.proxy.x_f__mutmut_2", "diff": MESSAGE}), encoding="utf-8"
    )
    aside = tmp_path / "aside.json"
    aside.write_text("{}", encoding="utf-8")
    out = tmp_path / "out.json"
    (root / "node" / "seriatim_node" / "proxy.py").write_text("", encoding="utf-8")  # not read
    args = ["--root", str(root), "--commit", commit[:12], str(survivors), str(aside), str(out)]

    status = sample.main(args)

    assert status == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["sample"] == ["seriatim_node.proxy.x_f__mutmut_1"]
    assert written["set_aside"] == [
        {"name": "seriatim_node.proxy.x_f__mutmut_2", "reason": "message-only"}
    ]
    assert written["seed"] == sample.SEED
    assert written["commit"] == commit
    assert written["survivors"]["proxy"] == 2
    assert written["survivors_sha256"] == sample.digest(sample.load_mutants(survivors))


@pytest.mark.parametrize("commit", ["not-a-commit", "0" * 40, "HEAD:node"])
def test_a_commit_the_repository_does_not_hold_is_refused(tmp_path: Path, commit: str) -> None:
    root, _ = tree(tmp_path)
    with pytest.raises(ValueError):
        sample.resolve_commit(root, commit)


@pytest.mark.parametrize(
    ("function", "diff"),
    [
        # g returns 1, not what f holds: the text of another function does not count
        ("x_g", "@@ -2 +2 @@\n-    return n + 1\n+    return n - 1\n"),
        # the right text at the wrong line
        ("x_f", "@@ -4 +4 @@\n-    return n + 1\n+    return n - 1\n"),
        # the right text with another indentation
        ("x_f", "@@ -5 +5 @@\n-        return n + 1\n+        return n - 1\n"),
        # context from another revision
        ("x_f", "@@ -4,2 +4,2 @@\n         pass\n-    return n + 1\n+    return n - 1\n"),
        ("x_missing", VALUE),
        ("x_f", ""),
        ("x_f", "@@ -5,2 +5 @@\n-    return n + 1\n"),
        # insertions past the end of the five-line function
        ("x_f", "@@ -6,0 +7 @@\n+    n += 1\n"),
        ("x_f", "@@ -99,0 +100 @@\n+    n += 1\n"),
    ],
)
def test_a_diff_from_another_revision_is_refused(tmp_path: Path, function: str, diff: str) -> None:
    root, commit = tree(tmp_path)
    check = sample.fit_checker(sample.source_reader(root, commit))
    with pytest.raises(ValueError):
        check(sample.Mutant(f"seriatim_node.proxy.{function}__mutmut_1", diff))


@pytest.mark.parametrize(
    ("function", "diff"),
    [
        ("x_f", VALUE),
        # insertion only
        (
            "x_f",
            "@@ -5 +5,2 @@\n+    n += 1\n     return n + 1\n",
        ),
        # insertions before the first line and right after the last
        ("x_f", "@@ -0,0 +1 @@\n+# new\n"),
        ("x_f", "@@ -5,0 +6 @@\n+    n += 1\n"),
        # a method, and a line holding a Unicode line separator
        ("xǁCǁh", '@@ -2,2 +2,2 @@\n     a = "\u2028"\n-    return 2\n+    return 3\n'),
    ],
)
def test_a_diff_that_fits_its_function_is_accepted(
    tmp_path: Path, function: str, diff: str
) -> None:
    root, commit = tree(tmp_path)
    check = sample.fit_checker(sample.source_reader(root, commit))
    assert check(sample.Mutant(f"seriatim_node.proxy.{function}__mutmut_1", diff)) is None


@pytest.mark.parametrize(
    ("key", "source"),
    [
        ("x_f", "def f():\n    return 1\n\n\ndef f():\n    return 2\n"),
        ("xǁCǁh", "class C:\n    def h(self):\n        return 2\n" * 2),
        (
            "xǁCǁh",
            "class C:\n    def h(self):\n        return 1\n\n    def h(self):\n        return 2\n",
        ),
    ],
)
def test_a_name_defined_twice_is_refused(key: str, source: str) -> None:
    check = sample.fit_checker({"proxy": source}.__getitem__)
    diff = "@@ -2 +2 @@\n-    return 2\n+    return 3\n"
    with pytest.raises(ValueError):
        check(sample.Mutant(f"seriatim_node.proxy.{key}__mutmut_1", diff))


@pytest.mark.parametrize("aside", ["{}", '{"seriatim_node.proxy.x_g__mutmut_1": "equivalent"}'])
def test_a_stale_diff_outside_the_sample_is_refused_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aside: str
) -> None:
    root, commit = tree(tmp_path / "tree")
    survivors = survivor_files(tmp_path / "survivors", {"x_f": VALUE, "x_g": VALUE})
    (tmp_path / "aside.json").write_text(aside, encoding="utf-8")
    monkeypatch.setattr(sample.draw, "__defaults__", (0,))  # nothing is drawn or classified
    args = ["--root", str(root), "--commit", commit, str(survivors)]
    with pytest.raises(ValueError):
        sample.main([*args, str(tmp_path / "aside.json"), str(tmp_path / "out.json")])
    assert not (tmp_path / "out.json").exists()


def mutmut_diffs(module: str, source: str, every: int) -> list[Any]:
    """Every ``every``-th mutant mutmut makes of ``source``, with its diff as mutmut prints it."""
    from mutmut.mutation.diff_apply import read_mutant_function, read_original_function
    from mutmut.mutation.file_mutation import mutate_file_contents

    path = f"node/seriatim_node/{module}.py"
    mutated = mutate_file_contents(path, source)
    parsed = libcst.parse_module(mutated.code)
    made = []
    for key in mutated.mutant_names[::every]:
        name = f"seriatim_node.{module}.{key}"
        functions = (read_original_function(parsed, name), read_mutant_function(parsed, name))
        before, after = (libcst.Module([f]).code.strip().split("\n") for f in functions)
        diff = "\n".join(unified_diff(before, after, path, path, lineterm=""))  # as mutmut
        made.append(sample.Mutant(name, diff))
    return made


# A method whose f-string holds both literal lines and code continued inside the braces.
MULTILINE = (
    "class C:\n"
    "    def h(self, value):\n"
    '        text = f"""literal\n'
    "  kept {value +\n"
    "            1} and {\n"
    "            value - 2\n"
    "        }\n"
    '          kept too"""\n'
    "        return text\n"
)


@pytest.mark.skipif(sys.platform == "win32", reason="mutmut does not run on Windows")
def test_mutmuts_diffs_of_a_multiline_fstring_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    from mutmut.configuration import reset_config

    monkeypatch.chdir(ROOT / "node")  # where mutmut's configuration is
    reset_config()
    check = sample.fit_checker({"proxy": MULTILINE}.__getitem__)

    made = mutmut_diffs("proxy", MULTILINE, 1)

    reset_config()
    assert made
    for mutant in made:
        assert check(mutant) is None


@pytest.mark.skipif(sys.platform == "win32", reason="mutmut does not run on Windows")
def test_every_diff_mutmut_makes_of_the_sampled_modules_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sampler rebuilds mutmut's per-function text; mutmut's own mutants must all fit it."""
    from mutmut.configuration import reset_config

    monkeypatch.chdir(ROOT / "node")  # where mutmut's configuration is
    reset_config()
    checked = 0
    for module in sample.MODULES:
        source = (ROOT / "node" / "seriatim_node" / f"{module}.py").read_text(encoding="utf-8")
        check = sample.fit_checker({module: source}.__getitem__)
        # a sample from every module, to keep the test short
        for mutant in mutmut_diffs(module, source, 25):
            assert check(mutant) is None
            checked += 1
    reset_config()
    assert checked > 50


def test_a_directory_with_no_survivors_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        sample.load_mutants(tmp_path)


def test_a_name_set_aside_twice_is_refused(tmp_path: Path) -> None:
    aside = tmp_path / "aside.json"
    aside.write_text('{"a": "x", "a": "y"}', encoding="utf-8")
    with pytest.raises(ValueError):
        sample.main(["--root", "r", "--commit", "c", "s", str(aside), "o"])


def test_no_sampled_module_is_one_the_earlier_round_mutated() -> None:
    earlier = {"auth", "capacity", "capture", "config", "gate", "num_ctx", "nvidia", "state"}
    package = {p.stem for p in (ROOT / "node" / "seriatim_node").glob("*.py")}
    assert not earlier & set(sample.MODULES)
    assert set(sample.MODULES) <= package
