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
    assert "::warning::survivor report JSON not written" in capsys.readouterr().out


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


def _pkg(tmp_path, monkeypatch, tests=True):
    pdir = tmp_path / "node"
    (pdir / "seriatim_node").mkdir(parents=True)
    (pdir / "seriatim_node" / "a.py").write_text(
        'def f(a, b):\n    raise ValueError("bad value")\n    return a + b\n'
    )
    (pdir / "pyproject.toml").write_text(
        '[tool.mutmut]\nonly_mutate = ["x"]\npytest_add_cli_args_test_selection = ["tests/node"]\n'
    )
    (tmp_path / "tests" / "node").mkdir(parents=True)
    (tmp_path / "tests" / "node" / "test_a.py").write_text("def test_a():\n    pass\n")
    monkeypatch.chdir(tmp_path)
    return pdir


def test_shard_survivors_classifies_each_survivor(tmp_path, monkeypatch):
    pdir = _pkg(tmp_path, monkeypatch)
    original = (pdir / "pyproject.toml").read_bytes()
    listed = [
        {"name": "m1", "file": "seriatim_node/a.py", "diff": MSG},
        {"name": "m2", "file": "seriatim_node/a.py", "diff": LOGIC},
    ]
    monkeypatch.setattr(mutation, "_helper", lambda d, args, **kw: listed)
    got = mutation.shard_survivors(Path("node"), "node", ["seriatim_node/a.py"], ["m1", "m2"], 60)
    assert [(r["name"], r["class"]) for r in got] == [("m1", "message-only"), ("m2", "behavioural")]
    assert all(r["pkg"] == "node" for r in got)
    assert (pdir / "pyproject.toml").read_bytes() == original  # patched only while it ran


@pytest.mark.parametrize("why", ["helper fails", "not a list", "unreadable source", "no time"])
def test_shard_survivors_warns_and_returns_nothing_when_it_cannot_report(
    tmp_path, monkeypatch, capsys, why
):
    pdir = _pkg(tmp_path, monkeypatch)
    original = (pdir / "pyproject.toml").read_bytes()

    def fake_helper(d, args, **kw):
        if why == "helper fails":
            raise mutation.GateError("boom")
        if why == "not a list":
            return {"x": 1}
        return [{"name": "m", "file": "missing.py", "diff": LOGIC}]

    monkeypatch.setattr(mutation, "_helper", fake_helper)
    timeout = 0 if why == "no time" else 60
    assert mutation.shard_survivors(Path("node"), "node", ["f.py"], ["m"], timeout) == []
    assert "::warning::survivor report for node/ unavailable" in capsys.readouterr().out
    assert (pdir / "pyproject.toml").read_bytes() == original


def test_selected_tests_are_the_packages_selection_and_their_conftests(tmp_path, monkeypatch):
    pdir = _pkg(tmp_path, monkeypatch)
    (tmp_path / "tests" / "conftest.py").write_text("ROOT = 1\n")
    (tmp_path / "tests" / "node" / "conftest.py").write_text("NODE = 1\n")
    (tmp_path / "tests" / "tools").mkdir()
    (tmp_path / "tests" / "tools" / "test_other.py").write_text("OTHER = 1\n")
    got = "".join(mutation.selected_tests(pdir) or [])
    assert "ROOT" in got and "NODE" in got and "def test_a" in got
    assert "OTHER" not in got  # tests the shard can't run are not evidence


@pytest.mark.parametrize(
    "toml",
    [
        "",
        "[tool.mutmut]\n",
        '[tool.mutmut]\npytest_add_cli_args_test_selection = ["nope"]\n',
        '[tool.mutmut]\npytest_add_cli_args_test_selection = ["../x"]\n',
    ],
)
def test_selected_tests_abstain_without_a_usable_selection(tmp_path, monkeypatch, toml):
    pdir = _pkg(tmp_path, monkeypatch)
    (pdir / "pyproject.toml").write_text(toml)
    assert mutation.selected_tests(pdir) is None


def test_platform_evidence_ignores_tests_outside_the_selection(tmp_path, monkeypatch):
    pdir = _pkg(tmp_path, monkeypatch)
    (tmp_path / "tests" / "tools").mkdir()
    (tmp_path / "tests" / "tools" / "test_other.py").write_text(
        'def test_p(monkeypatch):\n    monkeypatch.setattr("sys.platform", "plan9")\n'
    )
    diff = "--- a.py\n+++ a.py\n@@ -1,1 +1,1 @@\n-    return a + b\n+    return a - b"
    (pdir / "seriatim_node" / "a.py").write_text(
        "import sys\ndef f(a, b):\n"
        '    if sys.platform == "plan9":\n        return a + b\n    return 0\n'
    )
    monkeypatch.setattr(
        mutation,
        "_helper",
        lambda d, args, **kw: [{"name": "m", "file": "seriatim_node/a.py", "diff": diff}],
    )
    got = mutation.shard_survivors(Path("node"), "node", ["seriatim_node/a.py"], ["m"], 60)
    assert got[0]["class"] == "platform-unreachable"


def test_shard_package_records_a_pending_report_only_when_some_survived(tmp_path, monkeypatch):
    pdir = tmp_path / "node"
    pdir.mkdir()
    (pdir / "pyproject.toml").write_bytes(b'[tool.mutmut]\nonly_mutate = ["x"]\n')
    ns = ["n.x_f__mutmut_1", "n.x_f__mutmut_2"]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        mutation.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess([], 0)
    )
    monkeypatch.setattr(mutation, "staged", lambda pdir: contextlib.nullcontext())
    for answer, want in (
        (counts(killed=2, total=2), 0),
        (counts(killed=1, survived=1, total=2), 1),
    ):
        monkeypatch.setattr(mutation, "_helper", lambda d, args, answer=answer: answer)
        pending: list = []
        mutation.shard_package("node", ["seriatim_node/a.py"], ns, ns, pending)
        assert len(pending) == want


def _run_shard(tmp_path, monkeypatch, report):
    plan = plan_of({"node": names("n.x_f", 2)}, 1)
    pf = write(tmp_path / "plan.json", plan)
    out = tmp_path / "shard" / "shard-0.json"
    monkeypatch.setattr(
        mutation,
        "shard_package",
        lambda pkg, files, ns, gen, pending: (
            pending.append((pkg, files, ns)) or counts(killed=1, survived=1, total=2)
        ),
    )
    monkeypatch.setattr(mutation, "shard_survivors", report)
    mutation.run_shard(0, pf, out)
    return out


def test_the_shard_writes_its_counts_before_it_lists_survivors(tmp_path, monkeypatch):
    seen: list[dict] = []
    holder: list[Path] = []

    def report(pdir, pkg, files, ns, timeout):
        seen.append(json.loads(holder[0].read_text()))  # what a kill here would leave behind
        return [rec("n.x_f__mutmut_1", "behavioural")]

    holder.append(tmp_path / "shard" / "shard-0.json")
    out = _run_shard(tmp_path, monkeypatch, report)
    assert seen[0]["counts"]["node"]["survived"] == 1 and seen[0]["survivors"] == []
    final = json.loads(out.read_text())
    assert [r["name"] for r in final["survivors"]] == ["n.x_f__mutmut_1"]
    assert not out.with_name(out.name + ".part").exists()


def test_a_report_that_raises_leaves_the_counts_fragment(tmp_path, monkeypatch, capsys):
    def report(*a):
        raise RuntimeError("late")

    out = _run_shard(tmp_path, monkeypatch, report)
    assert json.loads(out.read_text())["counts"]["node"]["survived"] == 1
    assert "::warning::survivor report not stored" in capsys.readouterr().out


def test_the_report_gets_one_budget_across_packages(tmp_path, monkeypatch):
    clock = [1000.0]
    times: list[float] = []

    def report(d, pkg, fl, ns, t):
        times.append(t)
        clock[0] += 30
        return []

    monkeypatch.setattr(mutation.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutation, "shard_survivors", report)
    out = tmp_path / "f.json"
    mutation.add_survivors({}, [("a", [], []), ("b", [], []), ("c", [], [])], out, budget=70.0)
    assert times == [70.0, 40.0, 10.0]
    assert not out.exists()  # nothing to add: the fragment is left alone


def test_the_shard_gives_the_report_only_the_time_the_job_has_left(tmp_path, monkeypatch):
    clock = iter([0.0, mutation.SHARD_SECONDS - 100.0])  # started; then the counts are in
    monkeypatch.setattr(mutation.time, "monotonic", lambda: next(clock))
    asked: list[float] = []
    monkeypatch.setattr(mutation, "add_survivors", lambda f, p, o, budget: asked.append(budget))
    _run_shard(tmp_path, monkeypatch, lambda *a: [])
    assert asked == [100.0 - mutation.SHARD_MARGIN]  # negative: no time, so nothing runs
    assert asked[0] < 0


def test_the_budget_reaches_the_helper_and_bounds_classification(tmp_path, monkeypatch, capsys):
    pdir = _pkg(tmp_path, monkeypatch)
    seen: list[object] = []
    listed = [{"name": "m", "file": "seriatim_node/a.py", "diff": LOGIC}] * 2
    monkeypatch.setattr(
        mutation, "_helper", lambda d, args, **kw: seen.append(kw["timeout"]) or listed
    )
    assert len(mutation.shard_survivors(Path("node"), "node", ["f"], ["m"], 42.0)) == 2
    assert seen == [42.0]
    ticks = iter([0.0, 0.0, 99.0])  # deadline set; first item in time; second not
    monkeypatch.setattr(mutation.time, "monotonic", lambda: next(ticks))
    assert mutation.shard_survivors(Path("node"), "node", ["f"], ["m"], 42.0) == []
    assert "time budget is used up" in capsys.readouterr().out
    assert pdir.exists()


def test_an_empty_plan_writes_no_survivor_report(tmp_path, monkeypatch, capsys):
    plan = plan_of({}, 0)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    (tmp_path / "shards").mkdir()
    summary = tmp_path / "s.md"
    monkeypatch.setenv(
        "NEEDS",
        json.dumps(
            {"mutation-plan": {"result": "success"}, "mutation-shard": {"result": "skipped"}}
        ),
    )
    argv = [
        "--merge",
        str(tmp_path / "shards"),
        "--plan-file",
        str(pf),
        "--run",
        RUN,
        "--scope",
        "files",
    ]
    assert mutation.main([*argv, "--summary", str(summary)]) == 0
    assert not summary.exists()


def test_report_names_a_package_whose_survivors_are_missing():
    text, doc = mutation.survivor_report([], {"node": 1, "ppe": 0})
    assert doc["incomplete"] == {"node": {"survived": 1, "listed": 0}}
    assert "**Incomplete:** node/ has 1 survivors; the report lists 0" in text
    _, ok = mutation.survivor_report([], {"node": 0})
    assert ok["incomplete"] == {}  # zero survivors is not incomplete


def test_report_counts_unknown_classes_and_empty_diffs_and_malformed_records():
    found = [rec("n.a", "mystery"), rec("n.b", "behavioural", "")]
    text, doc = mutation.survivor_report(found, {"node": 2}, malformed=3)
    assert doc["counts"]["unclassified"] == 1 and "| unclassified | 1 |" in text
    assert doc["incomplete"] == {} and doc["malformed"] == 3 and doc["diff_unavailable"] == 1
    assert "3 malformed survivor record(s)" in text and "1 survivor(s) have no diff" in text


def test_merge_reports_expected_and_malformed(tmp_path):
    plan = plan_of({"node": names("n.x_f", 2)}, 1)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frag = fragment(plan, 0, {"node": counts(killed=1, survived=1, total=2)})
    frag["survivors"] = [{"junk": 1}]
    write(tmp_path / "shards" / "s" / "shard-0.json", frag)
    found: list[dict[str, str]] = []
    info: dict[str, object] = {}
    mutation.merge(tmp_path / "shards", pf, RUN, OK_NEEDS, "files", found, info)
    assert (found, info["expected"], info["malformed"]) == ([], {"node": 1}, 1)


def test_one_failing_output_does_not_stop_the_other(tmp_path, capsys):
    out = tmp_path / "o.json"
    mutation.write_survivor_report([rec("n", "behavioural")], tmp_path, out)  # a dir: no append
    assert json.loads(out.read_text())["counts"]["behavioural"] == 1
    assert "summary not written" in capsys.readouterr().out
    summary = tmp_path / "s.md"
    mutation.write_survivor_report(
        [rec("n", "behavioural")], summary, tmp_path / "file" / "x" / "o.json"
    )
    assert "Mutation survivors by class" in summary.read_text()


def test_the_summary_is_bounded_in_utf8_bytes_and_keeps_the_counts():
    big = LOGIC + "\n+" + "é" * 14000  # 28,000 bytes, 14,000 characters
    found = [rec(f"n.f__mutmut_{i}", "behavioural", big) for i in range(40)]
    text, doc = mutation.survivor_report(found)
    assert len(text.encode("utf-8")) <= mutation.SUMMARY_BYTES + 4096
    assert "| behavioural | 40 |" in text and "mutation-survivors` artifact" in text
    assert len(doc["survivors"]) == 40


def test_the_summary_leaves_room_for_what_the_step_already_wrote(tmp_path):
    summary = tmp_path / "s.md"
    summary.write_bytes(b"x" * (mutation.SUMMARY_LIMIT - 70 * 1024))
    found = [rec(f"n.f__mutmut_{i}", "behavioural", LOGIC * 400) for i in range(40)]
    mutation.write_survivor_report(found, summary, None)
    assert summary.stat().st_size <= mutation.SUMMARY_LIMIT
    assert "| behavioural | 40 |" in summary.read_text()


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
