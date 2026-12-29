"""Tests for the sampler of the mutkill experiment (#335; experiments/mutkill)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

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


def tree(root: Path) -> Path:
    (root / "node" / "seriatim_node").mkdir(parents=True)
    (root / "node" / "seriatim_node" / "proxy.py").write_text(
        'def f(n):\n    if n < 0:\n        raise ValueError("negative")\n    return n + 1\n',
        encoding="utf-8",
    )
    return root


def test_main_writes_the_sample_using_the_survivor_classes(tmp_path: Path) -> None:
    root = tree(tmp_path / "tree")
    survivors = tmp_path / "survivors"
    survivors.mkdir()
    diffs = {
        "message": '@@ -3 +3 @@\n-        raise ValueError("negative")\n'
        '+        raise ValueError("XXnegativeXX")\n',
        "value": "@@ -4 +4 @@\n-    return n + 1\n+    return n - 1\n",
    }
    for key, diff in diffs.items():
        doc = {"name": f"seriatim_node.proxy.x_{key}__mutmut_1", "diff": diff}
        (survivors / f"{key}.json").write_text(json.dumps(doc), encoding="utf-8")
    aside = tmp_path / "aside.json"
    aside.write_text("{}", encoding="utf-8")
    out = tmp_path / "out.json"
    args = ["--root", str(root), "--commit", "abc", str(survivors), str(aside), str(out)]

    status = sample.main(args)

    assert status == 0
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["sample"] == ["seriatim_node.proxy.x_value__mutmut_1"]
    assert written["set_aside"] == [
        {"name": "seriatim_node.proxy.x_message__mutmut_1", "reason": "message-only"}
    ]
    assert written["seed"] == sample.SEED
    assert written["commit"] == "abc"
    assert written["survivors"]["proxy"] == 2
    assert written["survivors_sha256"] == sample.digest(sample.load_mutants(survivors))


def test_a_directory_with_no_survivors_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        sample.load_mutants(tmp_path)


def test_a_diff_from_another_commit_is_refused(tmp_path: Path) -> None:
    classify = sample.classifier(tree(tmp_path))
    diff = "@@ -4 +4 @@\n-    return n + 2\n+    return n - 2\n"
    with pytest.raises(ValueError):
        classify(sample.Mutant("seriatim_node.proxy.x_f__mutmut_1", diff))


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
