"""Tests for the survivor report in the mutation gate (#324 part 2; TD-slice-1 Appendix B).

Report only: nothing here may change the gate's score or its pass/fail."""

from __future__ import annotations

import ast
import json
import time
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


def survivors_file(p: dict, k: int, records: list, of=None, **over) -> dict:
    """The report step's file for shard k (#400 F1)."""
    doc = {
        "schema": mutation.SURVIVORS_SCHEMA,
        "counts": mutation.counts_digest((of or fragment(p, k))["counts"]),
        "execution": (of or fragment(p, k))["execution"],
        "plan": mutation.plan_hash(p),
        "run": RUN,
        "shard": k,
        "survivors": records,
    }
    return {**doc, **over}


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
    frags, reps = tmp_path / "shards", tmp_path / "reports"
    want = []
    for k in (0, 1):
        mine = plan["shards"][k]["node"]
        frag = fragment(
            plan, k, {"node": counts(killed=len(mine) - 1, survived=1, total=len(mine))}
        )
        write(frags / f"mutation-shard-{k}" / f"shard-{k}.json", frag)
        want.append(mine[0])
        records = [rec(mine[0], "behavioural"), {"junk": 1}]
        write(
            reps / f"mutation-survivors-{k}" / f"survivors-{k}.json",
            survivors_file(plan, k, records, frag),
        )
    found: list[dict[str, str]] = []
    info: dict[str, object] = {}
    mutation.merge(frags, pf, RUN, OK_NEEDS, "files", found, info, reps)
    assert sorted(r["name"] for r in found) == sorted(want)
    assert info["malformed"] == 2  # the junk record of each file


def test_the_merge_never_fails_on_a_bad_or_foreign_survivor_file(tmp_path):
    plan = plan_of({"node": names("n.x_f", 2)}, 1)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frags, reps = tmp_path / "shards", tmp_path / "reports"
    frag = fragment(plan, 0, {"node": counts(killed=1, survived=1, total=2)})
    write(frags / "s" / "shard-0.json", frag)
    (reps / "x").mkdir(parents=True)
    (reps / "x" / "survivors-0.json").write_text("{")
    write(
        reps / "y" / "survivors-1.json",
        survivors_file(plan, 0, [rec("n", "behavioural")], frag, plan="other"),
    )
    write(reps / "z" / "survivors-2.json", survivors_file(plan, 7, [rec("n", "behavioural")], frag))
    stale = {"node": counts(killed=2, total=2)}  # an earlier attempt's counts: another digest
    write(
        reps / "w" / "survivors-3.json",
        survivors_file(
            plan, 0, [rec("n", "behavioural")], {"counts": stale, "execution": "exec-0"}
        ),
    )
    write(  # #400 F2: the same counts from another execution (a rerun)
        reps / "v" / "survivors-4.json",
        survivors_file(plan, 0, [rec("n", "behavioural")], frag, execution="exec-old"),
    )
    write(  # #400 F10: no execution token at all
        reps / "u" / "survivors-5.json",
        survivors_file(plan, 0, [rec("n", "behavioural")], frag, execution=None),
    )
    found: list[dict[str, str]] = []
    info: dict[str, object] = {}
    results = mutation.merge(frags, pf, RUN, OK_NEEDS, "files", found, info, reps)
    assert results["node"][1] == 2 and found == [] and info["malformed"] == 6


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
    frags, reps = tmp_path / "shards", tmp_path / "reports"
    frag = fragment(plan, 0, {"node": counts(killed=3, survived=1, total=4)})
    write(frags / "mutation-shard-0" / "shard-0.json", frag)
    write(
        reps / "mutation-survivors-0" / "survivors-0.json",
        survivors_file(plan, 0, [rec(plan["shards"][0]["node"][0], "behavioural")], frag),
    )
    summary, out = tmp_path / "s.md", tmp_path / "o.json"
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    argv = [
        "--merge",
        str(frags),
        "--plan-file",
        str(pf),
        "--run",
        RUN,
        "--scope",
        "files",
        "--survivors-in",
        str(reps),
    ]
    assert mutation.main(argv) == 0
    assert mutation.main([*argv, "--summary", str(summary), "--survivors-out", str(out)]) == 0
    assert "mutation score 75.0%" in capsys.readouterr().out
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


def _in(seconds: float) -> float:
    """A deadline this many seconds from now."""
    return mutation.time.monotonic() + seconds


def test_shard_survivors_classifies_each_survivor(tmp_path, monkeypatch):
    pdir = _pkg(tmp_path, monkeypatch)
    original = (pdir / "pyproject.toml").read_bytes()
    listed = [
        {"name": "m1", "file": "seriatim_node/a.py", "diff": MSG},
        {"name": "m2", "file": "seriatim_node/a.py", "diff": LOGIC},
    ]
    monkeypatch.setattr(mutation, "_helper", lambda d, args, **kw: listed)
    got = mutation.shard_survivors(
        Path("node"), "node", ["seriatim_node/a.py"], ["m1", "m2"], _in(60)
    )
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
    deadline = _in(-1) if why == "no time" else _in(60)
    assert mutation.shard_survivors(Path("node"), "node", ["f.py"], ["m"], deadline) == []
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
    got = mutation.shard_survivors(Path("node"), "node", ["seriatim_node/a.py"], ["m"], _in(60))
    assert got[0]["class"] == "platform-unreachable"


def _report(tmp_path, monkeypatch, survived=1, report=None):
    """Run the report step for shard 0 of a one-package plan; return (counts file, out file)."""
    plan = plan_of({"node": names("n.x_f", 2)}, 1)
    pf = write(tmp_path / "plan.json", plan)
    cf = write(
        tmp_path / "shard" / "shard-0.json",
        fragment(plan, 0, {"node": counts(killed=2 - survived, survived=survived, total=2)}),
    )
    out = tmp_path / "survivors" / "survivors-0.json"
    if report is not None:
        monkeypatch.setattr(mutation, "shard_survivors", report)
    return pf, cf, out


def test_the_shard_step_writes_only_the_counts(tmp_path, monkeypatch):
    plan = plan_of({"node": names("n.x_f", 2)}, 1)
    pf = write(tmp_path / "plan.json", plan)
    out = tmp_path / "shard" / "shard-0.json"
    monkeypatch.setattr(mutation, "shard_package", lambda *a: counts(killed=1, survived=1, total=2))
    monkeypatch.setattr(
        mutation, "shard_survivors", lambda *a: pytest.fail("the score step lists no survivors")
    )
    assert mutation.run_shard(0, pf, out) == 0
    assert json.loads(out.read_text())["counts"]["node"]["survived"] == 1
    assert "survivors" not in json.loads(out.read_text())


def test_the_report_step_writes_the_records_bound_to_the_plan(tmp_path, monkeypatch):
    pf, cf, out = _report(
        tmp_path, monkeypatch, report=lambda *a: [rec("n.x_f__mutmut_1", "behavioural")]
    )
    assert mutation.run_report(0, pf, cf, out) == 0
    doc = json.loads(out.read_text())
    assert doc["schema"] == mutation.SURVIVORS_SCHEMA and doc["shard"] == 0
    assert doc["plan"] == json.loads(cf.read_text())["plan"]
    assert [r["name"] for r in doc["survivors"]] == ["n.x_f__mutmut_1"]
    assert not out.with_name(out.name + ".part").exists()


def test_the_report_step_skips_a_package_with_no_survivors(tmp_path, monkeypatch):
    pf, cf, out = _report(
        tmp_path, monkeypatch, survived=0, report=lambda *a: pytest.fail("nothing to list")
    )
    assert mutation.run_report(0, pf, cf, out) == 0
    assert not out.exists()


def test_a_report_that_raises_or_has_foreign_counts_still_exits_zero(tmp_path, monkeypatch, capsys):
    def boom(*a):
        raise RuntimeError("late")

    pf, cf, out = _report(tmp_path, monkeypatch, report=boom)
    assert mutation.run_report(0, pf, cf, out) == 0
    assert mutation.run_report(1, pf, cf, out) == 0  # not this shard's counts
    assert capsys.readouterr().out.count("::warning::survivor report not stored") == 2
    assert not out.exists()


def test_the_report_has_one_deadline_for_every_package_and_the_classification(
    tmp_path, monkeypatch
):
    """#400 F1: the deadline is fixed when the step starts, and each package gets what is left."""
    clock = [1000.0]
    seen: list[float] = []

    def report(pdir, pkg, files, ns, deadline):
        seen.append(deadline)
        clock[0] += 30
        return []

    plan = plan_of({"node": names("n.x_f", 2), "gateway": names("g.x_f", 2)}, 1)
    pf = write(tmp_path / "plan.json", plan)
    cf = write(
        tmp_path / "shard-0.json",
        fragment(plan, 0, {p: counts(killed=1, survived=1, total=2) for p in ("node", "gateway")}),
    )
    monkeypatch.setattr(mutation.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mutation, "shard_survivors", report)
    mutation.run_report(0, pf, cf, tmp_path / "o.json", budget=70.0)
    assert seen == [1070.0, 1070.0]


def test_the_deadline_reaches_the_helper_and_bounds_classification(tmp_path, monkeypatch, capsys):
    pdir = _pkg(tmp_path, monkeypatch)
    seen: list[object] = []
    listed = [{"name": "m", "file": "seriatim_node/a.py", "diff": LOGIC}] * 2
    monkeypatch.setattr(
        mutation, "_helper", lambda d, args, **kw: seen.append(kw["timeout"]) or listed
    )
    clock = [100.0]
    monkeypatch.setattr(mutation.time, "monotonic", lambda: clock[0])
    assert len(mutation.shard_survivors(Path("node"), "node", ["f"], ["m"], 142.0)) == 2
    assert seen == [42.0]  # what is left of the one deadline
    ticks = iter([100.0, 100.0, 100.0, 199.0])  # in time for the first item only
    monkeypatch.setattr(mutation.time, "monotonic", lambda: next(ticks))
    assert mutation.shard_survivors(Path("node"), "node", ["f"], ["m"], 142.0) == []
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
            {
                "mutation-plan": {"result": "success"},
                "mutation-shard": {"result": "skipped"},
                "mutation-shard-selfhosted": {"result": "skipped"},
            }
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
    write(tmp_path / "shards" / "s" / "shard-0.json", frag)
    write(
        tmp_path / "reports" / "s" / "survivors-0.json",
        survivors_file(plan, 0, [{"junk": 1}], frag),
    )
    found: list[dict[str, str]] = []
    info: dict[str, object] = {}
    mutation.merge(
        tmp_path / "shards", pf, RUN, OK_NEEDS, "files", found, info, tmp_path / "reports"
    )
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
    frags, reps = tmp_path / "shards", tmp_path / "reports"
    frag = fragment(plan, 0, {"node": counts(survived=4, total=4)})
    write(frags / "mutation-shard-0" / "shard-0.json", frag)
    write(
        reps / "mutation-survivors-0" / "survivors-0.json",
        survivors_file(plan, 0, [rec(plan["shards"][0]["node"][0], "behavioural")], frag),
    )
    out = tmp_path / "o.json"
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    argv = [
        "--merge",
        str(frags),
        "--plan-file",
        str(pf),
        "--run",
        RUN,
        "--scope",
        "files",
        "--survivors-in",
        str(reps),
    ]
    assert mutation.main([*argv, "--survivors-out", str(out)]) == 1
    assert out.exists()
    blocked = tmp_path / "file"
    blocked.write_text("x")
    assert mutation.main([*argv, "--survivors-out", str(blocked / "x.json")]) == 1


def test_summary_fence_is_longer_than_any_run_in_the_diff():
    diff = LOGIC + "\n~~~~~~\n"
    text, _ = mutation.survivor_report([rec("n", "behavioural", diff)])
    assert "~~~~~~~diff" in text


def test_a_summary_that_cannot_be_measured_still_lets_the_json_through(tmp_path, monkeypatch):
    """#400 F2: the summary vanishing between exists() and stat() is the summary's failure."""
    summary = tmp_path / "s.md"
    summary.write_text("earlier\n")
    out = tmp_path / "o.json"
    real = Path.stat

    def stat(self, *a, **kw):
        if self == summary:
            raise FileNotFoundError("gone")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", stat)
    mutation.write_survivor_report([rec("n", "behavioural")], summary, out)
    assert json.loads(out.read_text())["counts"]["behavioural"] == 1
    assert summary.read_text() == "earlier\n"  # left alone


def test_the_append_is_budgeted_whole_and_the_summary_kept_as_it_is(tmp_path, capsys):
    """#400 F6: a summary with no room for the table is left as it is; the JSON is written."""
    summary = tmp_path / "s.md"
    summary.write_bytes(b"x" * (mutation.SUMMARY_LIMIT - 1))
    out = tmp_path / "o.json"
    mutation.write_survivor_report([rec("n", "behavioural")], summary, out)
    assert summary.stat().st_size == mutation.SUMMARY_LIMIT - 1
    assert out.exists() and "no room" in capsys.readouterr().out


def test_a_line_without_a_final_newline_does_not_absorb_the_heading(tmp_path):
    summary = tmp_path / "s.md"
    summary.write_bytes(b"earlier text")
    mutation.write_survivor_report([rec("n", "behavioural")], summary, None)
    lines = summary.read_text().splitlines()
    assert lines[0] == "earlier text" and lines[1].startswith("### Mutation survivors")


def test_the_whole_append_fits_exactly_or_is_left_out(tmp_path):
    text = "t" * 100
    summary = tmp_path / "s.md"
    summary.write_bytes(b"x" * (mutation.SUMMARY_LIMIT - 100))  # no final newline: one more byte
    mutation._append_summary(summary, text)
    assert summary.stat().st_size == mutation.SUMMARY_LIMIT - 100  # 1 + 100 would be one over
    mutation._append_summary(summary, "t" * 99)
    assert summary.stat().st_size == mutation.SUMMARY_LIMIT


def _selection(tmp_path, monkeypatch, args, test_text):
    pdir = tmp_path / "node"
    pdir.mkdir()
    (pdir / "pyproject.toml").write_text(
        '[tool.mutmut]\nonly_mutate = ["x"]\n'
        f"pytest_add_cli_args = {json.dumps(args)}\n"
        'pytest_add_cli_args_test_selection = ["tests/node"]\n'
    )
    (tmp_path / "tests" / "node").mkdir(parents=True)
    (tmp_path / "tests" / "node" / "test_a.py").write_text(test_text)
    monkeypatch.chdir(tmp_path)
    return pdir


def test_selected_tests_leave_out_the_tests_an_excluded_marker_removes(tmp_path, monkeypatch):
    """#400 F3: a platform fake in a `process`-marked test is not run by the shard, and the
    rest of the file still is."""
    text = (
        "import pytest\n"
        "@pytest.mark.process\n"
        "def test_p(monkeypatch):\n    fake_platform()\n\n"
        "@pytest.mark.behaviour\nclass TestB:\n    def test_b(self):\n        other()\n\n"
        "def test_kept():\n    kept()\n"
    )
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process and not behaviour"], text)
    got = "".join(mutation.selected_tests(pdir) or [])
    assert "kept()" in got and "fake_platform" not in got and "other()" not in got
    mod = "pytestmark = pytest.mark.process\ndef test_m():\n    gone()\ndef helper():\n    kept()\n"
    (tmp_path / "tests" / "node" / "test_a.py").write_text(mod)
    got = "".join(mutation.selected_tests(pdir) or [])
    assert "gone()" not in got and "kept()" in got  # the module's tests go; its helper stays
    (pdir / "pyproject.toml").write_text(
        (pdir / "pyproject.toml")
        .read_text()
        .replace('["-m", "not process and not behaviour"]', "[]")
    )
    assert mutation.selected_tests(pdir) == [mod]  # none excluded


@pytest.mark.parametrize(
    "applied",
    [
        "def test_a(request):\n    request.node.add_marker('process')\n",
        "@pytest.mark.parametrize('x', [pytest.param(1, marks=pytest.mark.process)])\n"
        "def test_a(x):\n    pass\n",
    ],
)
def test_selected_tests_abstain_when_an_excluded_marker_is_applied_another_way(
    tmp_path, monkeypatch, applied
):
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], applied)
    assert mutation.selected_tests(pdir) is None


def test_the_real_node_selection_is_readable_and_drops_the_process_tests(monkeypatch):
    """#400 review: against the repository's own config, platform evidence must stay on."""
    monkeypatch.chdir(mutation.HELPER.parents[2])
    got = mutation.selected_tests(Path("node"))
    assert got and not any("pytest.mark.process" in t for t in got)


def test_a_report_of_an_earlier_attempt_is_not_this_runs(tmp_path, monkeypatch):
    """#400 review: a re-run whose report finds nothing leaves no file of the first attempt."""
    pf, cf, out = _report(tmp_path, monkeypatch, report=lambda *a: [])
    out.parent.mkdir(parents=True)
    out.write_text("{}")
    assert mutation.run_report(0, pf, cf, out) == 0
    assert not out.exists()


def _fake_text(body: str) -> str:
    return "import pytest\n" + body


@pytest.mark.parametrize(
    ("body", "kept", "gone"),
    [
        (  # F3: a marked helper a selected test calls keeps its evidence
            "@pytest.mark.process\ndef set_win(monkeypatch):\n    win_fake()\n"
            "def test_a(monkeypatch):\n    set_win(monkeypatch)\n",
            "win_fake()",
            None,
        ),
        (  # F6: a marked class drops its tests only; a following test and its helper stay
            "@pytest.mark.process\nclass TestP:\n    def helper(self):\n        aid_fake()\n"
            "    def test_p(self):\n        p_fake()\n"
            "def test_next():\n    next_fake()\n",
            "next_fake()",
            "p_fake()",
        ),
        (  # F6: class pytestmark covers the class's tests, not the module's
            "class TestP:\n    pytestmark = pytest.mark.process\n    def test_p(self):\n"
            "        p_fake()\ndef test_next():\n    next_fake()\n",
            "next_fake()",
            "p_fake()",
        ),
        (  # F6: a marked method of a marked class: the inner removal doesn't shift the outer
            "@pytest.mark.process\nclass TestP:\n    @pytest.mark.process\n"
            "    def test_p(self):\n        p_fake()\n"
            "def test_next():\n    next_fake()\n",
            "next_fake()",
            "p_fake()",
        ),
    ],
)
def test_selected_tests_keep_helpers_and_scope_class_marks_locally(
    tmp_path, monkeypatch, body, kept, gone
):
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], _fake_text(body))
    got = "".join(mutation.selected_tests(pdir) or [])
    assert kept in got and (gone is None or gone not in got)


@pytest.mark.parametrize("expression", ["not process or smoke", "not (process and smoke)", "smoke"])
def test_an_unsupported_marker_expression_abstains(tmp_path, monkeypatch, expression):
    """#400 F7: only `not a and not b` is read; any other form is pytest's to evaluate."""
    text = _fake_text("@pytest.mark.process\n@pytest.mark.smoke\ndef test_a():\n    f()\n")
    pdir = _selection(tmp_path, monkeypatch, ["-m", expression], text)
    assert mutation.selected_tests(pdir) is None


def test_two_marker_expressions_abstain(tmp_path, monkeypatch):
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not a", "-m", "not b"], "x = 1\n")
    assert mutation.selected_tests(pdir) is None


def test_the_report_gets_no_time_when_the_job_has_none_left(tmp_path, monkeypatch, capsys):
    """#400 F1: time the job used before the process started comes off the budget."""
    pf, cf, out = _report(
        tmp_path, monkeypatch, report=lambda *a: pytest.fail("no time: no listing")
    )
    assert mutation.run_report(0, pf, cf, out, job_end=time.time() - 1) == 0
    assert not out.exists() and "no time left" in capsys.readouterr().out


def test_the_job_end_shortens_the_budget(tmp_path, monkeypatch):
    seen: list[float] = []
    pf, cf, out = _report(tmp_path, monkeypatch, report=lambda *a: seen.append(a[4]) or [])
    start = time.monotonic()
    mutation.run_report(0, pf, cf, out, job_end=time.time() + 30)
    assert seen and seen[0] - start <= 31


def test_a_classification_finishing_after_the_deadline_is_dropped(tmp_path, monkeypatch, capsys):
    """#400 F4: the last item is checked too."""
    clock = iter([0.0, 0.0, 0.0, 130.0, 130.0, 130.0, 130.0])
    monkeypatch.setattr(mutation.time, "monotonic", lambda: next(clock, 130.0))
    monkeypatch.setattr(
        mutation,
        "_helper",
        lambda d, args, **kw: [{"name": "m", "file": "seriatim_node/a.py", "diff": LOGIC}],
    )
    monkeypatch.chdir(tmp_path)
    (tmp_path / "node" / "seriatim_node").mkdir(parents=True)
    (tmp_path / "node" / "seriatim_node" / "a.py").write_text("x = 1\n")
    (tmp_path / "node" / "pyproject.toml").write_text('[tool.mutmut]\nonly_mutate = ["x"]\n')
    got = mutation.shard_survivors(Path("node"), "node", ["seriatim_node/a.py"], ["m"], 120.0)
    assert got == [] and "time budget" in capsys.readouterr().out


def test_the_final_json_is_whole_or_absent(tmp_path, monkeypatch):
    """#400 F8: a write that fails part way leaves no file under the upload name."""
    out = tmp_path / "r" / "mutation-survivors.json"
    real = Path.write_text

    def partial(self, data, *a, **kw):
        real(self, data[:12], *a, **kw)
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", partial)
    mutation.write_survivor_report([rec("n", "behavioural")], None, out)
    assert not out.exists() and not out.with_name(out.name + ".part").exists()


def test_a_failed_shard_report_write_leaves_no_part_file(tmp_path, monkeypatch):
    pf, cf, out = _report(tmp_path, monkeypatch, report=lambda *a: [rec("n", "behavioural")])
    monkeypatch.setattr(mutation.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("x")))
    assert mutation.run_report(0, pf, cf, out) == 0
    assert not out.exists() and not out.with_name(out.name + ".part").exists()


def _shard_setup(tmp_path, survived: int = 2):
    plan = plan_of({"node": names("n.x_f", 4)}, 1)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frag = fragment(plan, 0, {"node": counts(killed=4 - survived, survived=survived, total=4)})
    write(tmp_path / "shards" / "s" / "shard-0.json", frag)
    return plan, pf, frag, tmp_path / "shards", tmp_path / "reports"


def test_an_extra_file_in_either_artifact_cannot_change_the_other(tmp_path):
    """#400 F2: the counts directory is strict, the reports directory never fails the gate."""
    plan, pf, frag, frags, reps = _shard_setup(tmp_path)
    write(reps / "mutation-survivors" / "unexpected.json", {"x": 1})
    info: dict[str, object] = {}
    assert mutation.merge(frags, pf, RUN, OK_NEEDS, "files", [], info, reps)["node"][1] == 4
    assert info["malformed"] == 1
    write(frags / "s" / "survivors-unexpected.json", survivors_file(plan, 0, [], frag))
    with pytest.raises(mutation.GateError, match="unknown format"):
        mutation.merge(frags, pf, RUN, OK_NEEDS, "files", [], None, reps)


def test_a_report_must_hold_its_own_distinct_survivors_within_the_count(tmp_path):
    """#400 F6: a duplicate, a stranger and a surplus are dropped, never hide a missing one."""
    plan, pf, frag, frags, reps = _shard_setup(tmp_path, survived=2)
    a, b, c = plan["shards"][0]["node"][:3]
    write(
        reps / "r" / "survivors-0.json",
        survivors_file(
            plan,
            0,
            [rec(a, "behavioural"), rec(a, "behavioural"), rec("other", "behavioural")],
            frag,
        ),
    )
    found: list[dict[str, str]] = []
    info: dict[str, object] = {}
    mutation.merge(frags, pf, RUN, OK_NEEDS, "files", found, info, reps)
    assert [r["name"] for r in found] == [a] and info["malformed"] == 2
    assert info["expected"] == {"node": 2}  # one of two is missing: named Incomplete downstream
    write(
        reps / "r" / "survivors-0.json",
        survivors_file(plan, 0, [rec(n, "behavioural") for n in (a, b, c)], frag),
    )
    found, info = [], {}
    mutation.merge(frags, pf, RUN, OK_NEEDS, "files", found, info, reps)
    assert found == [] and info["malformed"] == 3  # more records than survivors: dropped whole


def test_a_report_finished_after_the_deadline_is_not_published(tmp_path, monkeypatch, capsys):
    """#400 F5: the clock passes the deadline while the file is written."""
    plan = plan_of({"node": names("n.x_f", 2)}, 1)
    pf = write(tmp_path / "plan.json", plan)
    frag = fragment(plan, 0, {"node": counts(killed=1, survived=1, total=2)})
    cf = write(tmp_path / "counts.json", frag)
    monkeypatch.setattr(
        mutation,
        "shard_survivors",
        lambda *a, **k: [rec(plan["shards"][0]["node"][0], "behavioural")],
    )
    ticks = iter([0.0, 5.0, 999.0])  # start, the check after classifying, the check after writing
    monkeypatch.setattr(mutation.time, "monotonic", lambda: next(ticks))
    out = tmp_path / "r" / "survivors-0.json"
    assert mutation.run_report(0, pf, cf, out, budget=100) == 0
    assert not out.exists() and not out.with_name(out.name + ".part").exists()
    assert "time budget is used up" in capsys.readouterr().out


def test_a_deselected_test_that_a_kept_test_calls_makes_the_report_abstain(tmp_path, monkeypatch):
    """#400 F3: `test_win` is deselected but `test_calls_it` runs it, so its evidence stays."""
    text = _fake_text(
        "@pytest.mark.process\ndef test_win(monkeypatch):\n"
        "    monkeypatch.setattr('sys.platform', 'win32')\n"
        "def test_calls_it():\n    test_win(None)\n"
    )
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], text)
    assert mutation.selected_tests(pdir) is None
    other = tmp_path / "tests" / "node" / "test_b.py"  # another file's import counts too
    other.write_text("from test_a import test_win\n")
    (tmp_path / "tests" / "node" / "test_a.py").write_text(
        _fake_text("@pytest.mark.process\ndef test_win():\n    fake()\n")
    )
    assert mutation.selected_tests(pdir) is None


def test_a_class_left_with_no_test_is_still_valid_source(tmp_path, monkeypatch):
    """#400 F4: removing the only method must not leave an empty suite."""
    text = _fake_text(
        "@pytest.mark.process\nclass TestP:\n    def test_p(self):\n        p_fake()\n"
        "def test_next():\n    next_fake()\n"
    )
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], text)
    got = mutation.selected_tests(pdir)
    assert got is not None
    ast.parse("".join(got))
    assert "next_fake()" in "".join(got) and "p_fake()" not in "".join(got)


@pytest.mark.parametrize(
    "args",
    [
        ["-m", "not process", "-mprocess"],
        ["-mnot process"],
        ["--markexpr=not process"],
        ["--mark", "not process"],
        ["-qm", "not process"],
    ],
)
def test_an_attached_marker_option_abstains(tmp_path, monkeypatch, args):
    """#400 F9: only a standalone -m or --markexpr is read; any other spelling abstains."""
    pdir = _selection(tmp_path, monkeypatch, args, _fake_text("def test_a():\n    f()\n"))
    assert mutation.selected_tests(pdir) is None


def test_a_deselected_class_that_another_file_imports_makes_the_report_abstain(
    tmp_path, monkeypatch
):
    """Self-review: the class runs again where it is imported, without its module's mark."""
    text = (
        "import pytest\npytestmark = pytest.mark.process\n"
        "class TestWin:\n    def test_w(self):\n        f()\n"
    )
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], text)
    (tmp_path / "tests" / "node" / "test_b.py").write_text("from test_a import TestWin\n")
    assert mutation.selected_tests(pdir) is None


def test_a_string_for_the_cli_args_abstains(tmp_path, monkeypatch):
    pdir = _selection(tmp_path, monkeypatch, "-m not process", "def test_a():\n    f()\n")
    assert mutation.selected_tests(pdir) is None


def test_a_second_report_for_one_shard_is_left_out(tmp_path):
    """Self-review of F6: two files for one shard would double its records."""
    plan, pf, frag, frags, reps = _shard_setup(tmp_path, survived=2)
    a, b = plan["shards"][0]["node"][:2]
    for d in ("one", "two"):
        write(reps / d / "survivors-0.json", survivors_file(plan, 0, [rec(a, "behavioural")], frag))
    found: list[dict[str, str]] = []
    info: dict[str, object] = {}
    mutation.merge(frags, pf, RUN, OK_NEEDS, "files", found, info, reps)
    assert [r["name"] for r in found] == [a] and info["malformed"] == 1


def test_a_deeply_nested_report_is_malformed_not_a_failure(tmp_path):
    """#400 F2: a report nested past the decoder's limit is counted and skipped; the score and
    its exit stay as the counts say."""
    plan, pf, frag, frags, reps = _shard_setup(tmp_path, survived=1)
    (reps / "r").mkdir(parents=True)
    (reps / "r" / "survivors-0.json").write_text("[" * 100000 + "]" * 100000)
    info: dict[str, object] = {}
    got = mutation.merge(frags, pf, RUN, OK_NEEDS, "files", [], info, reps)
    assert got["node"][0] == 0.75 and info["malformed"] == 1


def test_the_workflow_scores_without_the_report_and_budgets_the_report_inside_the_job():
    """#400 F1: the required jobs are as before; the report is its own job the rollup doesn't
    need, and the shard's report steps are capped by the clock, never by a longer job limit."""
    import re

    text = (Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml").read_text()

    def job(name: str) -> str:
        m = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.S | re.M)
        assert m, name
        return m.group(1)

    shard, score, report = job("mutation-shard"), job("mutation"), job("mutation-report")
    assert "timeout-minutes: 60" in shard and "timeout-minutes: 10\n" in score
    assert "--survivors" not in score and "--summary" not in score  # nothing optional in it
    assert "continue-on-error: true" in report and "--survivors-in" in report
    assert "mutation-report" not in re.search(r"^  ci:\n(.*?)(?=^  \S|\Z)", text, re.S | re.M)[1]
    assert "steps.budget.outputs.minutes" in shard  # the report and its upload wait on the clock
    assert shard.count("timeout-minutes") >= 4


def test_a_second_pytestmark_assignment_makes_the_report_abstain(tmp_path, monkeypatch):
    """#400 F3: `pytestmark = []` replaces the mark, so the test is collected and runs."""
    text = (
        "import pytest\npytestmark = pytest.mark.process\npytestmark = []\n"
        "def test_win(monkeypatch):\n    monkeypatch.setattr('sys.platform', 'win32')\n"
    )
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], text)
    assert mutation.selected_tests(pdir) is None
    nested = (
        "import pytest\nif True:\n    pytestmark = pytest.mark.process\ndef test_a():\n    f()\n"
    )
    (tmp_path / "tests" / "node" / "test_a.py").write_text(nested)
    assert mutation.selected_tests(pdir) is None  # one the walk did not read as a statement


def test_a_deselected_test_whose_definition_runs_code_makes_the_report_abstain(
    tmp_path, monkeypatch
):
    """#400 F3: a default argument that patches at definition time still happens."""
    text = "import pytest\n@pytest.mark.process\ndef test_win(x=patch_platform()):\n    pass\n"
    pdir = _selection(tmp_path, monkeypatch, ["-m", "not process"], text)
    assert mutation.selected_tests(pdir) is None
    plain = (
        "import pytest\n@pytest.mark.process\ndef test_win(x=1):\n    pass\n"
        "def test_k():\n    k()\n"
    )
    (tmp_path / "tests" / "node" / "test_a.py").write_text(plain)
    assert "k()" in "".join(mutation.selected_tests(pdir) or [])  # constants are safe


@pytest.mark.parametrize(
    "arg",
    [
        ["-k", "not test_fake"],
        ["-knot_x"],
        ["--deselect=tests/t.py::test_x"],
        ["--ignore", "x"],
        ["--lf"],
        ["--last"],
    ],
)
def test_an_option_that_selects_tests_makes_the_report_abstain(tmp_path, monkeypatch, arg):
    """#400 F5: -k, --deselect, --ignore and the last-failed modes change which tests run."""
    pdir = _selection(
        tmp_path, monkeypatch, ["-m", "not process", *arg], "def test_a():\n    f()\n"
    )
    assert mutation.selected_tests(pdir) is None


def test_the_helper_input_is_removed_when_writing_it_fails(tmp_path, monkeypatch):
    """#400 F7: a failure part-way through writing the helper's input leaves no file behind."""
    import tempfile

    _pkg(tmp_path, monkeypatch)
    made: list[str] = []
    real = tempfile.NamedTemporaryFile

    def tracking(*a, **kw):
        f = real(*a, **kw)
        made.append(f.name)
        return f

    def broken(obj, fp, *a, **kw):
        fp.write("{")
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", tracking)
    monkeypatch.setattr(mutation.json, "dump", broken)
    assert mutation.shard_survivors(Path("node"), "node", ["f.py"], ["m"], _in(60)) == []
    assert made and not any(Path(n).exists() for n in made)


@pytest.mark.parametrize(
    "source",
    [
        "@pytest.mark.process\ndef test_w(x: patch()):\n    pass\n",
        "@pytest.mark.process\ndef test_w() -> setup():\n    pass\n",
        "@register\n@pytest.mark.process\ndef test_w():\n    pass\n",
        "@pytest.mark.process\n@register()\ndef test_w():\n    pass\n",
        "@pytest.mark.process(arg=patch())\ndef test_w():\n    pass\n",
        "from shared import pytestmark\ndef test_w():\n    pass\n",
        "import shared as pytestmark\ndef test_w():\n    pass\n",
    ],
)
def test_a_dropped_test_that_runs_code_when_defined_or_imports_its_mark_abstains(source):
    """Self-review: an annotation, any non-marker decorator and an imported `pytestmark` count."""
    assert mutation._selected_text("import pytest\n" + source, {"process"}) is None


@pytest.mark.parametrize(
    "arg",
    [["--sw-skip"], ["--stepwise-skip"], ["--lfnf"], ["--last-failed-no-failures"], ["-o", "x=1"]],
)
def test_more_selecting_options_abstain(tmp_path, monkeypatch, arg):
    pdir = _selection(
        tmp_path, monkeypatch, ["-m", "not process", *arg], "def test_a():\n    f()\n"
    )
    assert mutation.selected_tests(pdir) is None


def test_the_score_alone_reads_no_report(tmp_path, monkeypatch):
    """Self-review: `--merge` with no report arguments does none of the report's bookkeeping."""
    seen: list[object] = []
    real = mutation.merge

    def spy(*a, **kw):
        seen.append(a[5])
        return real(*a, **kw)

    monkeypatch.setattr(mutation, "merge", spy)
    plan, pf, frag, frags, reps = _shard_setup(tmp_path)
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    argv = ["--merge", str(frags), "--plan-file", str(pf), "--run", RUN, "--scope", "files"]
    assert mutation.main(argv) == 1  # 2 of 4 killed: below the threshold, as the counts say
    assert seen == [None]
