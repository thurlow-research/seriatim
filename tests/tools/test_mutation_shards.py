"""Tests for the sharded mutation gate (#239; SPEC REQ-61; TD-slice-1 Appendix B)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mutation = load("mutation")
helper = load("mutmut_shard")

RUN = "123.1"
OK_NEEDS = {
    "mutation-plan": {"result": "success"},
    "mutation-shard": {"result": "success"},
}


def counts(**kw):
    base = dict.fromkeys(mutation.EXPECTED_KEYS, 0)
    base.update(kw)
    return base


def names(prefix: str, n: int) -> list[str]:
    return [f"{prefix}__mutmut_{i}" for i in range(1, n + 1)]


def plan_of(
    names_by_pkg: dict[str, list[str]], shards: int, run: str = RUN, scope: str = "files"
) -> dict:
    return {
        "schema": mutation.PLAN_SCHEMA,
        "base": "a" * 40,
        "run": run,
        "scope": scope,
        "packages": {
            p: {"files": ["seriatim_node/x.py"], "mutants": len(ns), "generated": sorted(ns)}
            for p, ns in names_by_pkg.items()
        },
        "shards": mutation.deal(names_by_pkg, shards) if shards else [],
    }


def write(path: Path, doc: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def fragment(plan: dict, k: int, per_pkg=None, run: str = RUN) -> dict:
    """A shard report in which every mutant was killed, unless per_pkg overrides it."""
    c = per_pkg or {p: counts(killed=len(ns), total=len(ns)) for p, ns in plan["shards"][k].items()}
    return {
        "schema": mutation.FRAGMENT_SCHEMA,
        "plan": mutation.plan_hash(plan),
        "run": run,
        "shard": k,
        "execution": f"exec-{k}",
        "counts": c,
    }


# --- plan --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "shards"), [(1, 1), (150, 1), (151, 2), (1199, 8), (1201, 8), (10_000, 8)]
)
def test_shard_count_is_a_fixed_cost_model_capped_at_8(total, shards):
    assert mutation.shard_count(total) == shards


def test_deal_spreads_each_function_round_robin_and_holds_every_mutant_once():
    by_pkg = {"node": names("seriatim_node.a.x_f", 5), "gateway": names("g.x_h", 2)}
    shards = mutation.deal(by_pkg, 3)
    assert len(shards) == 3
    dealt = [(p, m) for s in shards for p, ms in s.items() for m in ms]
    assert sorted(dealt) == sorted((p, m) for p, ms in by_pkg.items() for m in ms)
    sizes = [sum(len(v) for v in s.values()) for s in shards]
    assert max(sizes) - min(sizes) <= 1


def test_make_plan(monkeypatch):
    monkeypatch.setattr(
        mutation,
        "changed_files",
        lambda base: ["node/seriatim_node/a.py", "node/seriatim_node/b.py"],
    )
    seen = {}

    def fake_names(pkg, files):
        seen[pkg] = files
        return {"seriatim_node/a.py": names("seriatim_node.a.x_f", 160), "seriatim_node/b.py": []}

    monkeypatch.setattr(mutation, "mutant_names", fake_names)
    plan = mutation.make_plan("a" * 40, RUN, "files")
    assert seen == {"node": ["seriatim_node/a.py", "seriatim_node/b.py"]}
    assert plan["packages"] == {
        "node": {
            "files": ["seriatim_node/a.py", "seriatim_node/b.py"],
            "mutants": 160,
            "generated": sorted(names("seriatim_node.a.x_f", 160)),
        }
    }
    assert len(plan["shards"]) == 2 and plan["run"] == RUN and plan["scope"] == "files"
    with pytest.raises(mutation.GateError, match="--run"):
        mutation.make_plan("a" * 40, "123", "files")
    with pytest.raises(mutation.GateError, match="--scope"):
        mutation.make_plan("a" * 40, RUN, "lines")


def test_make_plan_with_nothing_changed_or_nothing_mutable(monkeypatch):
    monkeypatch.setattr(mutation, "changed_files", lambda base: [])
    assert mutation.make_plan("a" * 40, RUN, "functions")["shards"] == []
    monkeypatch.setattr(mutation, "changed_files", lambda base: ["node/seriatim_node/v.py"])
    monkeypatch.setattr(mutation, "mutant_names", lambda pkg, files: {files[0]: []})
    plan = mutation.make_plan("a" * 40, RUN, "files")
    assert plan["shards"] == [] and plan["packages"]["node"]["mutants"] == 0


def test_plan_mode_writes_the_plan_and_the_matrix(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mutation, "changed_files", lambda base: ["node/seriatim_node/a.py"])
    monkeypatch.setattr(
        mutation, "mutant_names", lambda pkg, files: {files[0]: names("n.x_f", 301)}
    )
    out, gh = tmp_path / "p" / "plan.json", tmp_path / "gh_output"
    gh.write_text("earlier=1\n")
    argv = ["--plan", str(out), "--base", "a" * 40, "--run", RUN, "--scope", "files",
            "--github-output", str(gh)]  # fmt: skip
    assert mutation.main(argv) == 0
    assert gh.read_text() == "earlier=1\nshards=[0, 1, 2]\n"
    assert mutation.load_plan(out)["packages"]["node"]["mutants"] == 301
    out_text = capsys.readouterr().out
    assert "3 shard(s)" in out_text and "node/: 301 of 301 mutants in scope (files)" in out_text
    assert mutation.main(["--plan", str(out), "--base", "a" * 40, "--run", RUN]) == 1


def test_plan_mode_with_nothing_changed_prints_the_notice(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mutation, "changed_files", lambda base: [])
    gh = tmp_path / "gh"
    assert mutation.main(["--plan", str(tmp_path / "p.json"), "--base", "a" * 40, "--run", RUN,
                          "--scope", "functions", "--github-output", str(gh)]) == 0  # fmt: skip
    assert gh.read_text() == "shards=[]\n"
    assert mutation.NOTHING_CHANGED in capsys.readouterr().out


def _bad_plans():
    good = plan_of({"node": names("n.x_f", 4)}, 2)
    yield "schema", {**good, "schema": "other/1"}, "unknown format"
    yield "not a dict", [], "unknown format"
    yield "shards not a list", {**good, "shards": {}}, "unknown format"
    yield "too many shards", {**good, "shards": [{"node": ["a"]}] * 9}, "malformed"
    yield "empty shard", {**good, "shards": [*good["shards"], {}]}, "malformed"
    yield "unknown package", {**good, "packages": {"evil": good["packages"]["node"]}}, "unknown"
    lost = [{"node": good["shards"][0]["node"]}, {"node": good["shards"][1]["node"][:1]}]
    yield "a mutant lost", {**good, "shards": lost}, "once each"
    twice = [{"node": ["n.x_f__mutmut_1"] * 2}, {"node": ["n.x_f__mutmut_3", "n.x_f__mutmut_4"]}]
    yield "a mutant twice", {**good, "shards": twice}, "once each"
    gen = good["packages"]["node"]["generated"]
    yield (
        "no files",
        {**good, "packages": {"node": {"files": [], "mutants": 4, "generated": gen}}},
        "malformed",
    )
    yield (
        "bad count",
        {**good, "packages": {"node": {"files": ["a"], "mutants": "4", "generated": gen}}},
        "malformed",
    )
    yield "no scope", {k: v for k, v in good.items() if k != "scope"}, "unknown scope"
    yield "bad scope", {**good, "scope": "lines"}, "unknown scope"
    for bad in (None, "x", [1], [""], [*gen, gen[0]]):
        yield (
            "bad generated",
            {**good, "packages": {"node": {**good["packages"]["node"], "generated": bad}}},
            "malformed",
        )
    yield (
        "dealt not generated",
        {**good, "packages": {"node": {**good["packages"]["node"], "generated": gen[1:]}}},
        "doesn't generate",
    )
    wider = {"node": {**good["packages"]["node"], "generated": [*gen, "n.x_g__mutmut_1"]}}
    yield "files scope short", {**good, "packages": wider}, "leaves out"
    extra = [*good["shards"][:1], {**good["shards"][1], "gateway": ["g"]}]
    yield "unplanned package", {**good, "shards": extra}, "doesn't"
    yield "names not strings", {**good, "shards": [{"node": [1, 2]}, {"node": [3, 4]}]}, "malformed"
    yield "names a number", {**good, "shards": [{"node": 4}, good["shards"][1]]}, "malformed"


@pytest.mark.parametrize(("why", "plan", "match"), list(_bad_plans()), ids=lambda v: str(v)[:20])
def test_load_plan_rejects_malformed_plans(tmp_path, why, plan, match):
    with pytest.raises(mutation.GateError, match=match):
        mutation.load_plan(write(tmp_path / "plan.json", plan))


def test_load_plan_accepts_a_functions_plan_that_leaves_mutants_out(tmp_path):
    plan = plan_of({"node": names("n.x_f", 2)}, 1, scope="functions")
    plan["packages"]["node"]["generated"] = sorted([*names("n.x_f", 2), "n.x_g__mutmut_1"])
    assert mutation.load_plan(write(tmp_path / "plan.json", plan)) == plan


def test_load_plan_missing_or_unreadable(tmp_path):
    with pytest.raises(mutation.GateError, match="no usable plan"):
        mutation.load_plan(tmp_path / "none.json")
    (tmp_path / "bad.json").write_text("{")
    with pytest.raises(mutation.GateError, match="no usable plan"):
        mutation.load_plan(tmp_path / "bad.json")


# --- the mutmut boundary -------------------------------------------------------------------


def fake_completed(rc=0, out=b"", err=b""):
    return subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


class FakePopen:
    """What _helper starts: answers communicate() with a canned (stdout, stderr), or times out
    once, and records how it was started and killed."""

    started: list = []

    def __init__(self, argv, **kw):
        FakePopen.started.append((argv, kw))
        self.pid = 4242
        self.returncode = FakePopen.rc
        self.killed = False

    rc = 0
    out = b""
    err = b""
    hang = False

    def communicate(self, timeout=None):
        if FakePopen.hang and not self.killed:
            self.killed = True
            raise subprocess.TimeoutExpired("uv", timeout)
        return FakePopen.out, FakePopen.err

    def kill(self):
        self.killed = True


def fake_popen(monkeypatch, rc=0, out=b"", err=b"", hang=False):
    FakePopen.started = []
    FakePopen.rc, FakePopen.out, FakePopen.err, FakePopen.hang = rc, out, err, hang
    monkeypatch.setattr(mutation.subprocess, "Popen", FakePopen)


def test_helper_runs_in_the_package_directory_and_reads_json(monkeypatch):
    fake_popen(monkeypatch, out=b"[1]")
    assert mutation._helper(Path("node"), ["names", "a.py"]) == [1]
    argv, kw = FakePopen.started[0]
    assert argv[-3:] == [str(mutation.HELPER), "names", "a.py"] and kw["cwd"] == Path("node")
    assert kw["start_new_session"] is False  # no timeout: no group to kill
    fake_popen(monkeypatch, rc=2, err=b"x\nboom")
    with pytest.raises(mutation.GateError, match="exited 2.*boom"):
        mutation._helper(Path("node"), ["names"])
    fake_popen(monkeypatch, out=b"no")
    with pytest.raises(mutation.GateError, match="no JSON"):
        mutation._helper(Path("node"), ["names"])


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX")
def test_a_helper_that_passes_its_timeout_is_killed_with_its_children(monkeypatch):
    """#400 F1: `uv run` starts a child that outlives the wrapper, so the whole group goes."""
    killed: list = []
    monkeypatch.setattr(mutation.os, "killpg", lambda pid, sig: killed.append((pid, sig)))
    fake_popen(monkeypatch, hang=True)
    with pytest.raises(subprocess.TimeoutExpired):
        mutation._helper(Path("node"), ["survivors", "f"], timeout=5.0)
    assert FakePopen.started[0][1]["start_new_session"] is True
    assert killed == [(4242, mutation.signal.SIGKILL)]


@pytest.mark.parametrize(
    ("answer", "match"),
    [
        ({"b.py": []}, "other files"),
        ([], "other files"),
        ({"a.py": "x"}, "bad list"),
        ({"a.py": [""]}, "bad list"),
        ({"a.py": ["m", "m"]}, "repeats"),
    ],
)
def test_mutant_names_checks_the_helpers_answer(monkeypatch, answer, match):
    monkeypatch.setattr(mutation, "_helper", lambda pdir, args: answer)
    with pytest.raises(mutation.GateError, match=match):
        mutation.mutant_names("node", ["a.py"])
    monkeypatch.setattr(mutation, "_helper", lambda pdir, args: {"a.py": ["z", "b"], "c.py": ["a"]})
    assert mutation.mutant_names("node", ["a.py", "c.py"]) == {"a.py": ["b", "z"], "c.py": ["a"]}


def test_helper_names_match_mutmuts_own_generator(monkeypatch):
    monkeypatch.chdir(ROOT / "node")
    got = helper.names(["seriatim_node/gate.py"])["seriatim_node/gate.py"]
    assert got == sorted(got) and len(got) == len(set(got)) > 0
    assert all(n.startswith("seriatim_node.gate.x") and "__mutmut_" in n for n in got)


def test_helper_stats_counts_only_the_shards_mutants_with_mutmuts_table(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    meta = tmp_path / "mutants" / "seriatim_node"
    meta.mkdir(parents=True)
    codes = {"k1": 1, "k3": 3, "s": 0, "nt": 33, "sk": 34, "to": 36, "sx": -24, "sg": -11,
             "su": 99, "nc": None, "tc": 37, "other": 0}  # fmt: skip
    (meta / "a.py.meta").write_text(json.dumps({"exit_code_by_key": codes}))
    files, planned = ["seriatim_node/a.py"], list(codes)
    wanted = [k for k in codes if k != "other"]  # "other" is another shard's
    got = helper.stats(files, planned, wanted)
    assert got == {
        "killed": 2,
        "survived": 1,
        "no_tests": 1,
        "skipped": 1,
        "timeout": 2,
        "segfault": 1,
        "suspicious": 1,
        "check_was_interrupted_by_user": 0,
        "total": 11,  # not checked and caught-by-type-check count in total only, as mutmut's
    }
    with pytest.raises(mutation.GateError, match="not checked"):
        mutation.score(got)  # so the gate's sum check refuses them
    with pytest.raises(SystemExit, match="1 unplanned, 0 missing"):
        helper.stats(files, planned[1:], wanted[1:])  # mutmut made one the plan never dealt
    with pytest.raises(SystemExit, match="0 unplanned, 1 missing"):
        helper.stats(files, [*planned, "absent"], wanted)
    with pytest.raises(SystemExit, match="doesn't hold"):
        helper.stats(files, planned, [*wanted, "absent"])


def test_helper_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(helper, "names", lambda files: {"f": files})
    assert helper.main(["names", "a.py"]) == 0
    assert json.loads(capsys.readouterr().out) == {"f": ["a.py"]}
    monkeypatch.setattr(helper, "stats", lambda f, p, w: {"n": len(f) + len(p) + len(w)})
    assert (
        helper.main(
            [
                "stats",
                str(
                    write(
                        tmp_path / "w.json",
                        {"files": ["f"], "generated": ["a", "b"], "wanted": ["a"]},
                    )
                ),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"n": 4}
    assert helper.main([]) == 2
    assert helper.main(["names"]) == 2


# --- shard ---------------------------------------------------------------------------------


def test_run_shard_reports_its_counts_bound_to_the_plan(tmp_path, monkeypatch):
    plan = plan_of({"node": names("n.x_f", 6)}, 2)
    pf = write(tmp_path / "plan.json", plan)
    seen = []

    def fake_package(pkg, files, ns, generated, found=None):
        assert generated == sorted(names("n.x_f", 6))
        seen.append((pkg, files, ns))
        return counts(killed=len(ns), total=len(ns))

    monkeypatch.setattr(mutation, "shard_package", fake_package)
    out = tmp_path / "o" / "shard-1.json"
    assert mutation.main(["--shard", "1", "--plan-file", str(pf), "--out", str(out)]) == 0
    assert seen == [("node", ["seriatim_node/x.py"], plan["shards"][1]["node"])]
    got = json.loads(out.read_text())
    assert got.pop("execution") not in ("", None)  # #400 F2: a token of this execution
    assert got == {k: v for k, v in fragment(plan, 1).items() if k != "execution"}
    assert mutation.main(["--shard", "2", "--plan-file", str(pf), "--out", str(out)]) == 1
    assert mutation.main(["--shard", "0", "--plan-file", str(pf)]) == 1


@pytest.mark.parametrize("outcome", ["ok", "run fails", "short count", "unchecked"])
def test_shard_package(tmp_path, monkeypatch, outcome):
    pdir = tmp_path / "node"
    pdir.mkdir()
    original = '[tool.mutmut]\nonly_mutate = ["seriatim_node/*"]\n'
    (pdir / "pyproject.toml").write_bytes(original.encode())  # LF, as the checkout has it
    ns = ["n.x_f__mutmut_1", "n.x_f__mutmut_2"]
    runs = []

    def fake_run(argv, **kw):
        runs.append(argv)
        assert 'only_mutate = ["seriatim_node/a.py"]' in (pdir / "pyproject.toml").read_text()
        return fake_completed(1 if outcome == "run fails" else 0)

    answer = {
        "ok": counts(killed=1, survived=1, total=2),
        "short count": counts(killed=1, total=1),
        "unchecked": counts(killed=1, total=2),
    }

    def fake_helper(d, args):
        assert args[0] == "stats" and json.loads(Path(args[1]).read_text()) == {
            "files": ["seriatim_node/a.py"],
            "generated": [*ns, "n.x_f__mutmut_3"],
            "wanted": ns,
        }
        return answer[outcome]

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mutation.subprocess, "run", fake_run)
    monkeypatch.setattr(mutation, "_helper", fake_helper)
    monkeypatch.setattr(mutation, "staged", lambda pdir: __import__("contextlib").nullcontext())
    if outcome == "ok":
        assert (
            mutation.shard_package("node", ["seriatim_node/a.py"], ns, [*ns, "n.x_f__mutmut_3"])
            == answer["ok"]
        )
        assert runs == [["uv", "run", "--frozen", "mutmut", "run", *ns]]
    else:
        with pytest.raises(mutation.GateError):
            mutation.shard_package("node", ["seriatim_node/a.py"], ns, [*ns, "n.x_f__mutmut_3"])
    assert (pdir / "pyproject.toml").read_bytes() == original.encode()


# --- merge ---------------------------------------------------------------------------------


@pytest.fixture
def two_shards(tmp_path):
    plan = plan_of({"node": names("n.x_f", 5), "gateway": names("g.x_h", 3)}, 2)
    pf = write(tmp_path / "plan" / "mutation-plan.json", plan)
    frags = tmp_path / "shards"
    return plan, pf, frags


def put(frags: Path, k: int, doc: object) -> None:
    write(frags / f"mutation-shard-{k}" / f"shard-{k}.json", doc)


def test_merge_sums_the_shards_per_package(two_shards):
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    s1 = {
        p: dict.fromkeys(mutation.EXPECTED_KEYS, 0)
        | {"killed": len(ns) - 1, "survived": 1, "total": len(ns)}
        for p, ns in plan["shards"][1].items()
    }
    put(frags, 1, fragment(plan, 1, s1))
    results = mutation.merge(frags, pf, RUN, OK_NEEDS, "files")
    assert results == {"node": ((5 - 1) / 5, 5), "gateway": ((3 - 1) / 3, 3)}


def test_merge_equals_the_single_runner_score(two_shards):
    """Summing the shards' counts gives what one export over every mutant would."""
    plan, pf, frags = two_shards
    per = []
    for k, shard in enumerate(plan["shards"]):
        c = {p: counts(killed=len(ns) - 1, timeout=1, total=len(ns)) for p, ns in shard.items()}
        per.append(c)
        put(frags, k, fragment(plan, k, c))
    single = {
        p: mutation.score(counts(killed=sum(c[p]["killed"] for c in per if p in c),
                                 timeout=sum(c[p]["timeout"] for c in per if p in c),
                                 total=plan["packages"][p]["mutants"]))
        for p in plan["packages"]
    }  # fmt: skip
    assert mutation.merge(frags, pf, RUN, OK_NEEDS, "files") == single


def _bad_merges(plan):
    def foreign_plan():
        other = plan_of({"node": names("n.x_f", 5), "gateway": names("g.x_h", 4)}, 2)
        return {**fragment(plan, 0), "plan": mutation.plan_hash(other)}

    yield "missing shard", {0: fragment(plan, 0)}, "no report from shard"
    yield "duplicate", {0: fragment(plan, 0), 1: fragment(plan, 0)}, "reported twice"
    yield "foreign plan", {0: foreign_plan(), 1: fragment(plan, 1)}, "another plan or run"
    yield "foreign run", {0: fragment(plan, 0, run="9.1"), 1: fragment(plan, 1)}, "another plan"
    yield "unknown shard", {0: {**fragment(plan, 0), "shard": 2}, 1: fragment(plan, 1)}, "no shard"
    yield (
        "shard not int",
        {0: {**fragment(plan, 0), "shard": "0"}, 1: fragment(plan, 1)},
        "no shard",
    )
    yield "schema", {0: {**fragment(plan, 0), "schema": "x"}, 1: fragment(plan, 1)}, "format"
    yield "not a dict", {0: [], 1: fragment(plan, 1)}, "format"
    no_counts = {k: v for k, v in fragment(plan, 0).items() if k != "counts"}
    yield "no counts", {0: no_counts, 1: fragment(plan, 1)}, "other packages"
    wrong_pkgs = fragment(plan, 0, {"node": counts()})
    yield "packages", {0: wrong_pkgs, 1: fragment(plan, 1)}, "other packages"
    short = {
        p: counts(killed=len(ns) - 1, total=len(ns) - 1) for p, ns in plan["shards"][0].items()
    }
    yield "short count", {0: fragment(plan, 0, short), 1: fragment(plan, 1)}, "counted"
    unchecked = {
        p: counts(killed=len(ns) - 1, total=len(ns)) for p, ns in plan["shards"][0].items()
    }
    yield "unchecked", {0: fragment(plan, 0, unchecked), 1: fragment(plan, 1)}, "not checked"


def test_merge_fails_closed(two_shards):
    plan, pf, frags = two_shards
    for why, docs, match in _bad_merges(plan):
        for d in frags.glob("*/*.json"):
            d.unlink()
        for k, doc in docs.items():
            put(frags, k, doc)
        with pytest.raises(mutation.GateError, match=match):
            mutation.merge(frags, pf, RUN, OK_NEEDS, "files")
        assert why


def test_merge_rejects_an_unreadable_report_and_a_plan_from_another_run(two_shards):
    plan, pf, frags = two_shards
    (frags / "x").mkdir(parents=True)
    (frags / "x" / "s.json").write_text("{")
    with pytest.raises(mutation.GateError, match="unreadable"):
        mutation.merge(frags, pf, RUN, OK_NEEDS, "files")
    for other in ("124.1", "123.0"):  # another run; an attempt before the plan's
        with pytest.raises(mutation.GateError, match="from run 123.1"):
            mutation.merge(frags, pf, other, OK_NEEDS, "files")
    with pytest.raises(mutation.GateError, match="--run"):
        mutation.merge(frags, pf, "123", OK_NEEDS, "files")


def test_merge_accepts_the_plan_after_re_run_failed_jobs(two_shards):
    """Re-running failed jobs keeps the plan job's attempt-1 plan; the merge runs at 2."""
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    put(frags, 1, fragment(plan, 1))
    assert mutation.merge(frags, pf, "123.2", OK_NEEDS, "files")
    put(frags, 1, fragment(plan, 1, run="123.2"))  # a report claiming another attempt
    with pytest.raises(mutation.GateError, match="another plan or run"):
        mutation.merge(frags, pf, "123.2", OK_NEEDS, "files")


def test_same_run():
    assert mutation.same_run("5.1", "5.1") and mutation.same_run("5.1", "5.3")
    assert not mutation.same_run("5.2", "5.1") and not mutation.same_run("6.1", "5.1")
    assert not mutation.same_run(None, "5.1") and not mutation.same_run("5", "5.1")


def test_merge_rejects_a_plan_whose_counts_its_shards_dont_hold(two_shards):
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    put(frags, 1, fragment(plan, 1))
    assert mutation.merge(frags, pf, RUN, OK_NEEDS, "files")
    lying = json.loads(pf.read_text())
    lying["packages"]["gateway"]["mutants"] = 4
    with pytest.raises(mutation.GateError, match="once each"):
        mutation.merge(frags, write(pf, lying), RUN, OK_NEEDS, "files")


@pytest.mark.parametrize(
    ("needs", "shards", "match"),
    [
        (
            {"mutation-plan": {"result": "failure"}, "mutation-shard": {"result": "skipped"}},
            2,
            "plan job",
        ),
        (
            {"mutation-plan": {"result": "success"}, "mutation-shard": {"result": "skipped"}},
            2,
            "shard job",
        ),
        (
            {"mutation-plan": {"result": "success"}, "mutation-shard": {"result": "failure"}},
            2,
            "shard job",
        ),
        (
            {"mutation-plan": {"result": "success"}, "mutation-shard": {"result": "cancelled"}},
            2,
            "shard job",
        ),
        (
            {"mutation-plan": {"result": "success"}, "mutation-shard": {"result": "success"}},
            0,
            "shard job",
        ),
        ({"mutation-plan": {"result": "success"}}, 2, "doesn't name"),
        ({**OK_NEEDS, "extra": {"result": "success"}}, 2, "doesn't name"),
        ([], 2, "doesn't name"),
        ({"mutation-plan": "x", "mutation-shard": {"result": "success"}}, 2, "plan job"),
    ],
)
def test_check_needs_fails_closed(needs: object, shards: int, match: str) -> None:
    with pytest.raises(mutation.GateError, match=match):
        mutation.check_needs(needs, shards)


def test_check_needs_passes() -> None:
    mutation.check_needs(OK_NEEDS, 3)
    skipped = {**OK_NEEDS, "mutation-shard": {"result": "skipped"}}
    mutation.check_needs(skipped, 0)


def test_main_merge(two_shards, monkeypatch, capsys):
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    s1 = {p: counts(survived=len(ns), total=len(ns)) for p, ns in plan["shards"][1].items()}
    put(frags, 1, fragment(plan, 1, s1))
    argv = ["--merge", str(frags), "--plan-file", str(pf), "--run", RUN, "--scope", "files"]
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    assert mutation.main(argv) == 1  # half survived: below 75 %
    out = capsys.readouterr().out
    assert "node: mutation score" in out and "below 75 %" in out
    monkeypatch.setenv("NEEDS", "not json")
    assert mutation.main(argv) == 1
    assert "NEEDS" in capsys.readouterr().out
    assert mutation.main(["--merge", str(frags)]) == 1


# One mutant of each package survives: node scores 4/5 and gateway 2/3, 66.7 %.
@pytest.mark.parametrize(("committed", "code"), [(66, 0), (67, 1)])
def test_main_merge_scores_against_the_refs_minimum(
    two_shards: tuple[dict[str, Any], Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    committed: int,
    code: int,
) -> None:
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    s1 = {
        p: dict.fromkeys(mutation.EXPECTED_KEYS, 0)
        | {"killed": len(ns) - 1, "survived": 1, "total": len(ns)}
        for p, ns in plan["shards"][1].items()
    }
    put(frags, 1, fragment(plan, 1, s1))
    repo = tmp_path / "repo"
    (repo / "ci").mkdir(parents=True)
    gates = repo / "ci" / "gates.toml"
    gates.write_text(f"[thresholds]\nmutation = {committed}\n")
    git = [
        "git",
        "-C",
        str(repo),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    for arguments in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "gates"]):
        subprocess.run([*git, *arguments], check=True)
    gates.write_text("[thresholds]\nmutation = 1\n")  # the worktree is not what --gates-ref reads
    monkeypatch.setattr(mutation, "GATES", gates)
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    argv = ["--merge", str(frags), "--plan-file", str(pf), "--run", RUN, "--scope", "files"]
    assert mutation.main([*argv, "--gates-ref", "HEAD"]) == code, capsys.readouterr().out
    assert mutation.main(argv) == 0  # without the ref, the worktree's 1 %


def test_main_merge_with_nothing_to_mutate(tmp_path, monkeypatch, capsys):
    skipped = json.dumps({**OK_NEEDS, "mutation-shard": {"result": "skipped"}})
    monkeypatch.setenv("NEEDS", skipped)
    empty = write(tmp_path / "plan.json", plan_of({}, 0))
    argv = [
        "--merge",
        str(tmp_path / "none"),
        "--plan-file",
        str(empty),
        "--run",
        RUN,
        "--scope",
        "files",
    ]
    assert mutation.main(argv) == 0
    assert mutation.NOTHING_CHANGED in capsys.readouterr().out
    no_code = write(tmp_path / "plan2.json", plan_of({"node": []}, 0))
    argv[3] = str(no_code)
    assert mutation.main(argv) == 0
    assert "no mutants to score" in capsys.readouterr().out


def test_main_needs_a_mode():
    assert mutation.main([]) == 1


def test_main_rejects_score_with_base(tmp_path, capsys):
    """Overseer F5: --score with --base is an error, as in the one-machine CLI."""
    assert mutation.main(["--score", str(tmp_path / "x.json"), "--base", "0" * 40]) == 1
    assert "not both" in capsys.readouterr().out


def test_merge_rejects_a_plan_of_another_scope(two_shards):
    """#240: a push to main must score the files scope; a PR plan can't stand in for it."""
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    put(frags, 1, fragment(plan, 1))
    with pytest.raises(mutation.GateError, match="scope is files, not functions"):
        mutation.merge(frags, pf, RUN, OK_NEEDS, "functions")
    assert mutation.main(["--merge", str(frags), "--plan-file", str(pf), "--run", RUN]) == 1
    pr_plan = {**plan, "scope": "functions"}  # the direction that guards main's backstop
    pf_pr = write(pf.with_name("pr-plan.json"), pr_plan)
    for k in (0, 1):
        put(frags, k, fragment(pr_plan, k))
    with pytest.raises(mutation.GateError, match="scope is functions, not files"):
        mutation.merge(frags, pf_pr, RUN, OK_NEEDS, "files")


# --- the changed-function scope (#240) ------------------------------------------------------

SEP = mutation.SEP

BEFORE = """\
import functools

LIMIT = 3


def plain(x):
    return x + 1


@functools.cache
def decorated(x):
    return x * 2


def doomed(x):
    return x - 1


def old_name(x):
    return x > 0


class Box:
    size = 1

    def method(self, x):
        return x + self.size

    def other(self, x):
        return x - self.size


def last(x):
    return x or 0
"""


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository with node/seriatim_node/m.py committed as BEFORE; returns (repo, base)."""
    root = tmp_path / "repo"
    (root / "node" / "seriatim_node").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.invalid")
    git(root, "config", "user.name", "t")
    git(root, "config", "commit.gpgsign", "false")
    (root / "node" / "seriatim_node" / "m.py").write_text(BEFORE)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root, git(root, "rev-parse", "HEAD")


def commit(root: Path, files: dict[str, str | None]) -> None:
    for rel, text in files.items():
        if text is None:
            (root / rel).unlink()
        else:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "change")


def fake_mutmut(monkeypatch, per_key: int = 2):
    """mutant_names as mutmut names them: <module>.<key>__mutmut_<n>, per_key per function."""

    def names_for(pkg, files):
        out = {}
        for f in files:
            module = f.removesuffix(".py").replace("/", ".")
            keys = mutation.function_spans(Path(pkg, f).read_bytes(), f)
            out[f] = sorted(f"{module}.{k}__mutmut_{i}" for k in keys for i in range(per_key))
        return out

    monkeypatch.setattr(mutation, "mutant_names", names_for)


def scoped_keys(plan: dict) -> set[str]:
    return {mutation.mutant_key(m) for s in plan["shards"] for m in s.get("node", [])}


def test_function_spans_cover_functions_methods_and_decorators():
    spans = mutation.function_spans(BEFORE, "m.py")
    assert spans["x_decorated"] == [(10, 12)]  # from the decorator line
    assert spans[f"x{SEP}Box{SEP}method"] == [(26, 27)]
    assert "x_functools" not in spans and "x_LIMIT" not in spans
    nested = "class A:\n    class B:\n        def f(self):\n            pass\n"
    assert mutation.function_spans(nested, "n.py") == {}  # mutmut leaves nested classes alone
    twice = (
        "class P:\n    @property\n    def v(self):\n        return 1\n\n"
        "    @v.setter\n    def v(self, x):\n        pass\n"
    )
    assert mutation.function_spans(twice, "p.py") == {f"x{SEP}P{SEP}v": [(2, 4), (6, 8)]}
    asyn = "async def go():\n    return 1\n"
    assert mutation.function_spans(asyn, "a.py") == {"x_go": [(1, 2)]}
    with pytest.raises(mutation.GateError, match="can't parse"):
        mutation.function_spans("def (:\n", "bad.py")


def test_our_keys_match_mutmuts_own_names(monkeypatch):
    """Every mutant mutmut generates for gate.py and proxy.py maps to a function or method
    the AST walk finds, so the filter never falls back to whole-file by accident."""
    monkeypatch.chdir(ROOT / "node")
    for f in ("seriatim_node/gate.py", "seriatim_node/proxy.py"):
        got = helper.names([f])[f]
        spans = mutation.function_spans(Path(f).read_text(encoding="utf-8"), f)
        assert got and {mutation.mutant_key(m) for m in got} <= set(spans)


@pytest.mark.parametrize(
    ("why", "edit", "want"),
    [
        ("a changed method", lambda s: s.replace("x + self.size", "x + 2 * self.size"),
         {f"x{SEP}Box{SEP}method"}),
        ("a changed function", lambda s: s.replace("return x + 1", "return x + 2"), {"x_plain"}),
        ("a changed decorator", lambda s: s.replace("@functools.cache", "@functools.lru_cache"),
         {"x_decorated"}),
        ("module-level code only", lambda s: s.replace("LIMIT = 3", "LIMIT = 4"), set()),
        ("a class attribute only", lambda s: s.replace("size = 1", "size = 2"), set()),
        ("a renamed function", lambda s: s.replace("def old_name", "def new_name"),
         {"x_new_name"}),
        # A deletion touches the lines either side of it: here the blank line before it and
        # old_name's def, so old_name counts in (the filter errs toward mutating more).
        ("a deleted function", lambda s: s.replace("def doomed(x):\n    return x - 1\n\n\n", ""),
         {"x_old_name"}),
        ("a function's last line", lambda s: s.replace("    return x or 0\n", "    pass\n"),
         {"x_last"}),
        ("a new function", lambda s: s + "\n\ndef fresh(x):\n    return -x\n", {"x_fresh"}),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)  # fmt: skip
def test_functions_scope_keeps_only_the_touched_functions(repo, monkeypatch, why, edit, want):
    root, base = repo
    commit(root, {"node/seriatim_node/m.py": edit(BEFORE)})
    fake_mutmut(monkeypatch)
    plan = mutation.make_plan(base, RUN, "functions")
    info = plan["packages"]["node"]
    assert scoped_keys(plan) == want, why
    assert info["mutants"] == 2 * len(want)
    assert len(info["generated"]) > info["mutants"]  # the file's other functions stay out
    files_plan = mutation.make_plan(base, RUN, "files")  # main's backstop: the whole file
    assert files_plan["packages"]["node"]["mutants"] == len(info["generated"])


SPLIT_BEFORE = (
    "def f(values):\n    values.append(1)\n    values.append(2)\n\n\ndef h():\n    return 0\n"
)


@pytest.mark.parametrize(
    ("why", "after", "want"),
    [
        # git emits @@ -2,0 +3,2 @@: no old line goes, yet f loses its second append to g.
        ("a def extracted from inside f",
         SPLIT_BEFORE.replace("    values.append(2)", "\ndef g(values):\n    values.append(2)"),
         {"x_f", "x_g"}),
        ("a def inserted between f and h",
         SPLIT_BEFORE.replace("\n\ndef h", "\n\ndef g():\n    return 1\n\n\ndef h"),
         {"x_g"}),
        # @@ -3,0 +4 @@: the gap is f's last line, so the insertion is after f, not inside it.
        ("a statement right under f's last line",
         SPLIT_BEFORE.replace("    values.append(2)\n", "    values.append(2)\nY = 2\n"),
         set()),
    ],
    ids=lambda v: v if isinstance(v, str) and len(v) < 40 else "",
)  # fmt: skip
def test_functions_scope_keeps_a_function_an_insertion_splits(repo, monkeypatch, why, after, want):
    """overseer F6 on #246: an insertion inside a function's old span keeps that function,
    and one just after it (even with no blank line between) leaves it out."""
    root, _ = repo
    path = "node/seriatim_node/s.py"
    commit(root, {path: SPLIT_BEFORE})
    base = git(root, "rev-parse", "HEAD")
    commit(root, {path: after})
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(base, RUN, "functions")) == want, why


MOVE_BEFORE = "class A:\n    def f(self):\n        return 1\n\n    def g(self):\n        return 2\n"
MOVE_SAME = (
    'class A:\n    def f(self):\n        return 1\n\n\nclass B:\n    """doc"""\n\n'
    "    def f(self):\n        return 2\n"
)


@pytest.mark.parametrize(
    ("why", "after", "want"),
    [
        # @@ -4,0 +5 @@: only `class B:` is added; g's own lines are unchanged but its key
        # moves from A.g to B.g.
        ("a method moved to an inserted class",
         MOVE_BEFORE.replace("    def g", "class B:\n    def g"),
         {f"x{SEP}B{SEP}g"}),
        ("a renamed class",
         MOVE_BEFORE.replace("class A:", "class C:"),
         {f"x{SEP}C{SEP}f", f"x{SEP}C{SEP}g"}),
        # Only `class B:` goes: B's docstring and f join A, whose key A.f exists already;
        # the moved f now overrides A's own, so A.f counts.
        ("a class header deleted onto a same-named method",
         MOVE_SAME.replace("class B:\n", ""),
         {f"x{SEP}A{SEP}f"}),
    ],
    ids=lambda v: v if isinstance(v, str) and len(v) < 40 else "",
)  # fmt: skip
def test_functions_scope_keeps_a_method_whose_class_changes(repo, monkeypatch, why, after, want):
    """overseer F10 on #246: a method whose unchanged lines lay outside its key's spans at
    the merge base counts, even when none of its own lines changed."""
    root, _ = repo
    path = "node/seriatim_node/k.py"
    commit(root, {path: MOVE_SAME if "same-named" in why else MOVE_BEFORE})
    base = git(root, "rev-parse", "HEAD")
    commit(root, {path: after})
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(base, RUN, "functions")) == want, why


@pytest.mark.parametrize(
    ("line", "want"),
    [(1, 1), (4, 4), (5, None), (6, 5), (7, None), (8, 7), (9, 9)],
)
def test_old_line_maps_unchanged_lines_across_insertions_and_deletions(line, want):
    # @@ -4,0 +5 @@ inserts new 5; @@ -6 +7 @@ changes old 6 into new 7;
    # @@ -8 +8,0 @@ deletes old 8, after new 8.
    assert mutation.old_line([(4, 0, 5, 1), (6, 1, 7, 1), (8, 1, 8, 0)], line) == want


def test_functions_scope_counts_a_new_or_moved_file_whole(repo, monkeypatch):
    root, base = repo
    commit(root, {"node/seriatim_node/m.py": None, "node/seriatim_node/moved.py": BEFORE,
                  "node/seriatim_node/fresh.py": "def a(x):\n    return x\n"})  # fmt: skip
    fake_mutmut(monkeypatch)
    plan = mutation.make_plan(base, RUN, "functions")
    info = plan["packages"]["node"]
    assert info["files"] == ["seriatim_node/fresh.py", "seriatim_node/moved.py"]
    assert info["mutants"] == len(info["generated"]) == 2 * (1 + 7)


def test_functions_scope_keeps_mutants_it_cannot_attribute(repo, monkeypatch):
    """A mutant whose key names no function of its file (module-level code, should a mutmut
    version mutate it) always counts: the filter fails toward mutating more."""
    root, base = repo
    commit(root, {"node/seriatim_node/m.py": BEFORE.replace("LIMIT = 3", "LIMIT = 4")})
    monkeypatch.setattr(
        mutation,
        "mutant_names",
        lambda pkg, files: {files[0]: ["seriatim_node.m.x_plain__mutmut_1",
                                       "seriatim_node.m.x_LIMIT__mutmut_1"]},
    )  # fmt: skip
    plan = mutation.make_plan(base, RUN, "functions")
    assert plan["shards"] == [{"node": ["seriatim_node.m.x_LIMIT__mutmut_1"]}]


def test_functions_scope_with_no_touched_function_plans_no_shards(repo, monkeypatch, tmp_path):
    root, base = repo
    commit(root, {"node/seriatim_node/m.py": BEFORE.replace("LIMIT = 3", "LIMIT = 4")})
    fake_mutmut(monkeypatch)
    out = tmp_path / "plan.json"
    argv = ["--plan", str(out), "--base", base, "--run", RUN, "--scope", "functions"]
    assert mutation.main(argv) == 0
    plan = mutation.load_plan(out)
    assert plan["shards"] == [] and plan["packages"]["node"]["mutants"] == 0


def test_touched_lines(repo):
    root, base = repo
    text = BEFORE.replace("return x + 1", "return x + 2").replace("LIMIT = 3\n", "")
    commit(root, {"node/seriatim_node/m.py": text})
    # LIMIT's line was deleted (old 3; new: the lines either side); plain's return changed.
    mb = mutation.merge_base(base)
    assert mb == base
    got = mutation.touched_lines(mb, "node/seriatim_node/m.py")
    assert got == ({3, 7}, {2, 3, 6}, set(), [(3, 1, 2, 0), (7, 1, 6, 1)])
    assert mutation.base_source(mb, "node/seriatim_node/m.py") == BEFORE.encode()
    for call in (mutation.touched_lines, mutation.base_source):
        with pytest.raises(mutation.GateError, match="40-character"):
            call("HEAD", "node/seriatim_node/m.py")
    with pytest.raises(mutation.GateError, match="40-character"):
        mutation.merge_base("HEAD")
    with pytest.raises(mutation.GateError, match="git diff failed"):
        mutation.touched_lines("b" * 40, "node/seriatim_node/m.py")
    with pytest.raises(mutation.GateError, match="git show failed"):
        mutation.base_source("b" * 40, "node/seriatim_node/m.py")
    with pytest.raises(mutation.GateError, match="git merge-base failed"):
        mutation.merge_base("b" * 40)
    with pytest.raises(mutation.GateError, match="git diff failed"):
        mutation.added_files("b" * 40)


def test_the_merge_base_not_base_is_the_old_side(repo, monkeypatch):
    """The old side is the merge base: main moving on after the branch point (here,
    rewriting plain) leaves the PR's scope as its own diff makes it."""
    root, base = repo
    git(root, "checkout", "-q", "-b", "pr")
    commit(root, {"node/seriatim_node/m.py": BEFORE.replace("return x - 1", "return x - 2")})
    git(root, "checkout", "-q", "main")
    commit(root, {"node/seriatim_node/m.py": BEFORE.replace("return x + 1", "return x + 9")})
    main_head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "pr")
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(main_head, RUN, "functions")) == {"x_doomed"}


def test_deleting_a_functions_last_statement_keeps_it(repo, monkeypatch):
    """Overseer F1 on d59d8a9: with a blank line and a comment before it, a deleted last
    statement's neighbours both lie outside the function's new span; its old span maps it."""
    root, base = repo
    two = BEFORE.replace("    return x - 1\n", "    y = x - 1\n\n    # then\n    return y\n")
    commit(root, {"node/seriatim_node/m.py": two})
    base = git(root, "rev-parse", "HEAD")
    commit(root, {"node/seriatim_node/m.py": two.replace("    return y\n", "")})
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(base, RUN, "functions")) == {"x_doomed"}


def test_an_old_side_that_does_not_parse_counts_whole(repo, monkeypatch, capsys):
    root, base = repo
    commit(root, {"node/seriatim_node/m.py": BEFORE + "def (:\n"})
    base = git(root, "rev-parse", "HEAD")
    commit(root, {"node/seriatim_node/m.py": BEFORE.replace("return x + 1", "return x + 2")})
    fake_mutmut(monkeypatch)
    info = mutation.make_plan(base, RUN, "functions")["packages"]["node"]
    assert info["mutants"] == len(info["generated"]) > 0
    assert "m.py: counted whole" in capsys.readouterr().out


def test_an_existing_file_with_a_bom_parses(repo, monkeypatch):
    """Overseer F2 on d59d8a9: a UTF-8 BOM is valid Python; the spans honour it."""
    root, base = repo
    path = root / "node" / "seriatim_node" / "m.py"
    path.write_bytes(b"\xef\xbb\xbf" + BEFORE.encode())
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "bom")
    base = git(root, "rev-parse", "HEAD")
    path.write_bytes(b"\xef\xbb\xbf" + BEFORE.replace("return x + 1", "return x + 2").encode())
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "edit")
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(base, RUN, "functions")) == {"x_plain"}


def test_mutant_key_strips_only_mutmuts_own_suffix():
    """Overseer F5 on d59d8a9: a function whose name holds __mutmut_ keeps its own key."""
    assert mutation.mutant_key("p.m.x_f__mutmut_meta__mutmut_3") == "x_f__mutmut_meta"
    assert mutation.mutant_key(f"p.m.x{SEP}C{SEP}m__mutmut_12") == f"x{SEP}C{SEP}m"
    assert mutation.mutant_key("p.m.x_f") == "x_f"


def test_a_diff_attribute_or_colour_cannot_hide_the_hunks(repo, monkeypatch):
    """Self-review F1: `*.py -diff` (or colour) would print no hunk header; with --text and
    --no-color the hunks are still read, so the changed function stays in scope."""
    root, base = repo
    git(root, "config", "color.ui", "always")
    changed = BEFORE.replace("return x + 1", "return x + 2")
    commit(root, {".gitattributes": "*.py -diff\n", "node/seriatim_node/m.py": changed})
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(base, RUN, "functions")) == {"x_plain"}


def test_a_file_whose_diff_has_no_hunk_counts_whole(repo, monkeypatch, capsys):
    """A file git says changed but whose diff has no hunk (a mode-only change) counts whole."""
    root, base = repo
    git(root, "update-index", "--chmod=+x", "node/seriatim_node/m.py")
    git(root, "commit", "-q", "-m", "mode only")
    fake_mutmut(monkeypatch)
    info = mutation.make_plan(base, RUN, "functions")["packages"]["node"]
    assert info["mutants"] == len(info["generated"]) > 0
    assert "m.py: counted whole" in capsys.readouterr().out


def test_a_file_with_a_lone_cr_counts_whole(repo, monkeypatch):
    """Self-review F3: Python ends a line at a lone CR and git doesn't, so the spans and the
    hunks would disagree; such a file counts whole."""
    root, base = repo
    text = BEFORE.replace("return x + 1", '"""a\rb"""\n    return x + 2')
    commit(root, {"node/seriatim_node/m.py": text})
    fake_mutmut(monkeypatch)
    info = mutation.make_plan(base, RUN, "functions")["packages"]["node"]
    assert info["mutants"] == len(info["generated"]) > 0


def test_a_lone_cr_at_the_merge_base_counts_whole(repo, monkeypatch):
    """A PR that removes a lone CR: the old side's lines would be miscounted, so whole."""
    root, base = repo
    commit(
        root,
        {"node/seriatim_node/m.py": BEFORE.replace("return x + 1", '"""a\rb"""\n    return x + 1')},
    )
    base = git(root, "rev-parse", "HEAD")
    commit(root, {"node/seriatim_node/m.py": BEFORE.replace("return x - 1", "return x - 2")})
    fake_mutmut(monkeypatch)
    info = mutation.make_plan(base, RUN, "functions")["packages"]["node"]
    assert info["mutants"] == len(info["generated"]) > 0


STATIC = """\
class K:
    @staticmethod
    def s(x):
        return x + 1

    def t(self, x):
        return x - 1
"""


def test_a_changed_decorator_line_alone_keeps_its_method(repo, monkeypatch):
    """Self-review F4: mutmut mutates a @staticmethod method; a change to the decorator
    line alone keeps it in scope."""
    root, base = repo
    commit(root, {"node/seriatim_node/k.py": STATIC})
    base = git(root, "rev-parse", "HEAD")
    commit(root, {"node/seriatim_node/k.py": STATIC.replace("@staticmethod", "@staticmethod  # x")})
    fake_mutmut(monkeypatch)
    assert scoped_keys(mutation.make_plan(base, RUN, "functions")) == {f"x{SEP}K{SEP}s"}
