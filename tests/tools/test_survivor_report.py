"""Tests for the survivor report in the mutation gate (#324 part 2; TD-slice-1 Appendix B).

Report only: nothing here may change the gate's score or its pass/fail."""

from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path

import pytest
from test_mutation_shards import (
    OK_NEEDS,
    RUN,
    counts,
    fragment,
    helper,
    mutation,
    names,
    plan_of,
    write,
)

MSG = (
    "--- a.py\n+++ a.py\n@@ -1,1 +1,1 @@\n"
    '-    raise ValueError("bad value")\n+    raise ValueError("XXbad valueXX")'
)
LOGIC = "--- a.py\n+++ a.py\n@@ -1,1 +1,1 @@\n-    return a + b\n+    return a - b"


def rec(name: str, kind: str, diff: str = LOGIC, pkg: str = "node") -> dict[str, str]:
    return {"pkg": pkg, "file": "seriatim_node/a.py", "name": name, "class": kind, "diff": diff}


def test_report_counts_every_class_and_lists_behavioural_first():
    found = [
        rec("n.f__mutmut_3", "message-only", MSG),
        rec("n.f__mutmut_2", "behavioural"),
        rec("n.f__mutmut_1", "platform-unreachable"),
    ]
    text, doc = mutation.survivor_report(found)
    assert doc["counts"] == {"behavioural": 1, "platform-unreachable": 1, "message-only": 1}
    assert [r["name"] for r in doc["survivors"]] == [
        "n.f__mutmut_2",
        "n.f__mutmut_1",
        "n.f__mutmut_3",
    ]
    assert "| behavioural | 1 |" in text and "| message-only | 1 |" in text
    assert "`n.f__mutmut_2`" in text and "return a - b" in text
    assert "bad value" not in text  # only behavioural diffs are listed


def test_report_with_no_survivors_has_zero_counts_and_no_list():
    text, doc = mutation.survivor_report([])
    assert doc["counts"] == {"behavioural": 0, "platform-unreachable": 0, "message-only": 0}
    assert "#### " not in text


def test_report_caps_the_summary_but_not_the_json():
    found = [rec(f"n.f__mutmut_{i}", "behavioural") for i in range(mutation.SUMMARY_DIFFS + 5)]
    text, doc = mutation.survivor_report(found)
    assert text.count("~~~~diff") == mutation.SUMMARY_DIFFS
    assert f"showing {mutation.SUMMARY_DIFFS} of {len(found)}" in text
    assert len(doc["survivors"]) == len(found)


def test_fragment_survivors_keeps_only_well_formed_records():
    good = rec("n.f__mutmut_1", "behavioural")
    assert mutation.fragment_survivors([good]) == [good]
    assert mutation.fragment_survivors(None) == []  # a fragment from before the report
    assert mutation.fragment_survivors("x") == []
    bad = [{"name": "n"}, 3, {**good, "diff": 5}]
    assert mutation.fragment_survivors(bad) == []


def test_merge_collects_the_survivors_of_every_shard(tmp_path):
    plan = plan_of({"node": names("n.x_f", 4)}, 2)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frags = tmp_path / "shards"
    for k in (0, 1):
        frag = fragment(plan, k)
        frag["survivors"] = [rec(f"n.x_f__mutmut_{k}", "behavioural"), {"junk": 1}]
        write(frags / f"mutation-shard-{k}" / f"shard-{k}.json", frag)
    found: list[dict[str, str]] = []
    mutation.merge(frags, pf, RUN, OK_NEEDS, "files", found)
    assert sorted(r["name"] for r in found) == ["n.x_f__mutmut_0", "n.x_f__mutmut_1"]


def test_write_report_to_the_summary_and_the_json(tmp_path):
    summary, out = tmp_path / "summary.md", tmp_path / "r" / "mutation-survivors.json"
    summary.write_text("earlier\n")
    mutation.write_survivor_report([rec("n.f__mutmut_1", "behavioural")], summary, out)
    assert summary.read_text().startswith("earlier\n### Mutation survivors")
    doc = json.loads(out.read_text())
    assert doc["schema"] == "seriatim-mutation-survivors/1"
    assert doc["counts"]["behavioural"] == 1


def test_write_report_with_no_target_does_nothing(tmp_path):
    mutation.write_survivor_report([rec("n", "behavioural")], None, None)


def test_a_failed_report_warns_and_never_raises(tmp_path, capsys):
    blocked = tmp_path / "file"
    blocked.write_text("x")
    mutation.write_survivor_report([], None, blocked / "sub" / "out.json")  # parent is a file
    assert "::warning::survivor report not written" in capsys.readouterr().out


def test_main_merge_writes_the_report_without_changing_the_result(tmp_path, monkeypatch, capsys):
    plan = plan_of({"node": names("n.x_f", 4)}, 1)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frags = tmp_path / "shards"
    frag = fragment(plan, 0, {"node": counts(killed=4, total=4)})
    frag["survivors"] = [rec("n.x_f__mutmut_1", "behavioural")]
    write(frags / "mutation-shard-0" / "shard-0.json", frag)
    summary, out = tmp_path / "s.md", tmp_path / "o.json"
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    argv = ["--merge", str(frags), "--plan-file", str(pf), "--run", RUN, "--scope", "files"]
    assert mutation.main(argv) == 0
    assert mutation.main([*argv, "--summary", str(summary), "--survivors-out", str(out)]) == 0
    assert "mutation score 100.0%" in capsys.readouterr().out
    assert json.loads(out.read_text())["counts"]["behavioural"] == 1
    assert "Mutation survivors by class" in summary.read_text()


def test_helper_survivors_lists_only_the_wanted_survivors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    meta = tmp_path / "mutants" / "seriatim_node"
    meta.mkdir(parents=True)
    codes = {"live": 0, "dead": 1, "other": 0, "bad": 0}
    (meta / "a.py.meta").write_text(json.dumps({"exit_code_by_key": codes}))

    import mutmut.mutation.diff_apply as diff_apply

    def fake_diff(name, source=None, path=None):
        if name == "bad":
            raise RuntimeError("no diff")
        return f"diff of {name} in {Path(path).as_posix()}"

    monkeypatch.setattr(diff_apply, "get_diff_for_mutant", fake_diff)
    got = helper.survivors(["seriatim_node/a.py"], ["live", "dead", "bad"])  # "other" is elsewhere
    assert got == [
        {"name": "bad", "file": "seriatim_node/a.py", "diff": ""},
        {
            "name": "live",
            "file": "seriatim_node/a.py",
            "diff": "diff of live in seriatim_node/a.py",
        },
    ]


def test_helper_main_survivors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(helper, "survivors", lambda f, w: [{"name": "n", "file": f[0], "diff": ""}])
    doc = write(tmp_path / "w.json", {"files": ["f"], "generated": ["a"], "wanted": ["a"]})
    assert helper.main(["survivors", str(doc)]) == 0
    assert json.loads(capsys.readouterr().out) == [{"name": "n", "file": "f", "diff": ""}]


def test_shard_survivors_classifies_each_survivor(tmp_path, monkeypatch):
    pdir = tmp_path / "node"
    (pdir / "seriatim_node").mkdir(parents=True)
    (pdir / "seriatim_node" / "a.py").write_text(
        'def f(a, b):\n    raise ValueError("bad value")\n    return a + b\n'
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    pass\n")
    monkeypatch.chdir(tmp_path)
    listed = [
        {"name": "m1", "file": "seriatim_node/a.py", "diff": MSG},
        {"name": "m2", "file": "seriatim_node/a.py", "diff": LOGIC},
    ]
    monkeypatch.setattr(mutation, "_helper", lambda d, args, **kw: listed)
    got = mutation.shard_survivors(Path("node"), "node", "shard.json")
    assert [(r["name"], r["class"]) for r in got] == [("m1", "message-only"), ("m2", "behavioural")]
    assert all(r["pkg"] == "node" for r in got)


@pytest.mark.parametrize("why", ["helper fails", "not a list", "unreadable source"])
def test_shard_survivors_warns_and_returns_nothing_when_it_cannot_report(
    tmp_path, monkeypatch, capsys, why
):
    monkeypatch.chdir(tmp_path)

    def fake_helper(d, args, **kw):
        if why == "helper fails":
            raise mutation.GateError("boom")
        if why == "not a list":
            return {"x": 1}
        return [{"name": "m", "file": "missing.py", "diff": LOGIC}]

    monkeypatch.setattr(mutation, "_helper", fake_helper)
    assert mutation.shard_survivors(Path("node"), "node", "s.json") == []
    assert "::warning::survivor report for node/ unavailable" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("answer", "listed"),
    [(counts(killed=2, total=2), 0), (counts(killed=1, survived=1, total=2), 1)],
)
def test_shard_package_lists_survivors_only_when_some_survived(
    tmp_path, monkeypatch, answer, listed
):
    pdir = tmp_path / "node"
    pdir.mkdir()
    (pdir / "pyproject.toml").write_bytes(b'[tool.mutmut]\nonly_mutate = ["x"]\n')
    ns = ["n.x_f__mutmut_1", "n.x_f__mutmut_2"]
    asked: list[str] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        mutation.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess([], 0)
    )
    monkeypatch.setattr(mutation, "staged", lambda pdir: contextlib.nullcontext())
    monkeypatch.setattr(mutation, "_helper", lambda d, args: answer)
    monkeypatch.setattr(
        mutation,
        "shard_survivors",
        lambda d, pkg, f: asked.append(pkg) or [rec(ns[0], "behavioural")],
    )
    found: list[dict[str, str]] = []
    mutation.shard_package("node", ["seriatim_node/a.py"], ns, ns, found)
    assert (len(found), len(asked)) == (listed, listed)


def test_main_merge_below_threshold_still_fails_with_the_report(tmp_path, monkeypatch):
    plan = plan_of({"node": names("n.x_f", 4)}, 1)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frags = tmp_path / "shards"
    frag = fragment(plan, 0, {"node": counts(survived=4, total=4)})
    frag["survivors"] = [rec("n.x_f__mutmut_1", "behavioural")]
    write(frags / "mutation-shard-0" / "shard-0.json", frag)
    out = tmp_path / "o.json"
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    argv = ["--merge", str(frags), "--plan-file", str(pf), "--run", RUN, "--scope", "files"]
    assert mutation.main([*argv, "--survivors-out", str(out)]) == 1
    assert out.exists()
    blocked = tmp_path / "file"
    blocked.write_text("x")
    assert mutation.main([*argv, "--survivors-out", str(blocked / "x.json")]) == 1


def test_summary_fence_is_longer_than_any_run_in_the_diff():
    diff = LOGIC + "\n~~~~~~\n"
    text, _ = mutation.survivor_report([rec("n", "behavioural", diff)])
    assert "~~~~~~~diff" in text
