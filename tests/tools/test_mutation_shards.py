"""Tests for the sharded mutation gate (#239; SPEC REQ-61; TD-slice-1 Appendix B)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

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
OK_NEEDS = {"mutation-plan": {"result": "success"}, "mutation-shard": {"result": "success"}}


def counts(**kw):
    base = dict.fromkeys(mutation.EXPECTED_KEYS, 0)
    base.update(kw)
    return base


def names(prefix: str, n: int) -> list[str]:
    return [f"{prefix}__mutmut_{i}" for i in range(1, n + 1)]


def plan_of(names_by_pkg: dict[str, list[str]], shards: int, run: str = RUN) -> dict:
    return {
        "schema": mutation.PLAN_SCHEMA,
        "base": "a" * 40,
        "run": run,
        "packages": {
            p: {"files": ["seriatim_node/x.py"], "mutants": len(ns)}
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
        return names("seriatim_node.a.x_f", 160)

    monkeypatch.setattr(mutation, "mutant_names", fake_names)
    plan = mutation.make_plan("a" * 40, RUN)
    assert seen == {"node": ["seriatim_node/a.py", "seriatim_node/b.py"]}
    assert plan["packages"] == {
        "node": {"files": ["seriatim_node/a.py", "seriatim_node/b.py"], "mutants": 160}
    }
    assert len(plan["shards"]) == 2 and plan["run"] == RUN
    with pytest.raises(mutation.GateError, match="--run"):
        mutation.make_plan("a" * 40, "123")


def test_make_plan_with_nothing_changed_or_nothing_mutable(monkeypatch):
    monkeypatch.setattr(mutation, "changed_files", lambda base: [])
    assert mutation.make_plan("a" * 40, RUN)["shards"] == []
    monkeypatch.setattr(mutation, "changed_files", lambda base: ["node/seriatim_node/v.py"])
    monkeypatch.setattr(mutation, "mutant_names", lambda pkg, files: [])
    plan = mutation.make_plan("a" * 40, RUN)
    assert plan["shards"] == [] and plan["packages"]["node"]["mutants"] == 0


def test_plan_mode_writes_the_plan_and_the_matrix(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mutation, "changed_files", lambda base: ["node/seriatim_node/a.py"])
    monkeypatch.setattr(mutation, "mutant_names", lambda pkg, files: names("n.x_f", 301))
    out, gh = tmp_path / "p" / "plan.json", tmp_path / "gh_output"
    gh.write_text("earlier=1\n")
    argv = ["--plan", str(out), "--base", "a" * 40, "--run", RUN, "--github-output", str(gh)]
    assert mutation.main(argv) == 0
    assert gh.read_text() == "earlier=1\nshards=[0, 1, 2]\n"
    assert mutation.load_plan(out)["packages"]["node"]["mutants"] == 301
    assert "3 shard(s)" in capsys.readouterr().out
    assert mutation.main(["--plan", str(out), "--base", "a" * 40]) == 1


def test_plan_mode_with_nothing_changed_prints_the_notice(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mutation, "changed_files", lambda base: [])
    gh = tmp_path / "gh"
    assert mutation.main(["--plan", str(tmp_path / "p.json"), "--base", "a" * 40, "--run", RUN,
                          "--github-output", str(gh)]) == 0  # fmt: skip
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
    yield "no files", {**good, "packages": {"node": {"files": [], "mutants": 4}}}, "malformed"
    yield "bad count", {**good, "packages": {"node": {"files": ["a"], "mutants": "4"}}}, "malformed"
    extra = [*good["shards"][:1], {**good["shards"][1], "gateway": ["g"]}]
    yield "unplanned package", {**good, "shards": extra}, "doesn't"
    yield "names not strings", {**good, "shards": [{"node": [1, 2]}, {"node": [3, 4]}]}, "malformed"
    yield "names a number", {**good, "shards": [{"node": 4}, good["shards"][1]]}, "malformed"


@pytest.mark.parametrize(("why", "plan", "match"), list(_bad_plans()), ids=lambda v: str(v)[:20])
def test_load_plan_rejects_malformed_plans(tmp_path, why, plan, match):
    with pytest.raises(mutation.GateError, match=match):
        mutation.load_plan(write(tmp_path / "plan.json", plan))


def test_load_plan_missing_or_unreadable(tmp_path):
    with pytest.raises(mutation.GateError, match="no usable plan"):
        mutation.load_plan(tmp_path / "none.json")
    (tmp_path / "bad.json").write_text("{")
    with pytest.raises(mutation.GateError, match="no usable plan"):
        mutation.load_plan(tmp_path / "bad.json")


# --- the mutmut boundary -------------------------------------------------------------------


def fake_completed(rc=0, out=b"", err=b""):
    return subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


def test_helper_runs_in_the_package_directory_and_reads_json(monkeypatch):
    calls = []
    monkeypatch.setattr(
        mutation.subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw)) or fake_completed(out=b"[1]"),
    )
    assert mutation._helper(Path("node"), ["names", "a.py"]) == [1]
    argv, kw = calls[0]
    assert argv[-3:] == [str(mutation.HELPER), "names", "a.py"] and kw["cwd"] == Path("node")
    monkeypatch.setattr(
        mutation.subprocess, "run", lambda argv, **kw: fake_completed(2, err=b"x\nboom")
    )
    with pytest.raises(mutation.GateError, match="exited 2.*boom"):
        mutation._helper(Path("node"), ["names"])
    monkeypatch.setattr(mutation.subprocess, "run", lambda argv, **kw: fake_completed(out=b"no"))
    with pytest.raises(mutation.GateError, match="no JSON"):
        mutation._helper(Path("node"), ["names"])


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
    assert mutation.mutant_names("node", ["a.py", "c.py"]) == ["a", "b", "z"]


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
                        {"files": ["f"], "planned": ["a", "b"], "wanted": ["a"]},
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

    def fake_package(pkg, files, ns, planned):
        assert sorted(planned) == sorted(names("n.x_f", 6))
        seen.append((pkg, files, ns))
        return counts(killed=len(ns), total=len(ns))

    monkeypatch.setattr(mutation, "shard_package", fake_package)
    out = tmp_path / "o" / "shard-1.json"
    assert mutation.main(["--shard", "1", "--plan-file", str(pf), "--out", str(out)]) == 0
    assert seen == [("node", ["seriatim_node/x.py"], plan["shards"][1]["node"])]
    assert json.loads(out.read_text()) == fragment(plan, 1)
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
            "planned": [*ns, "n.x_f__mutmut_3"],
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
        p: counts(killed=len(ns) - 1, survived=1, total=len(ns))
        for p, ns in plan["shards"][1].items()
    }
    put(frags, 1, fragment(plan, 1, s1))
    results = mutation.merge(frags, pf, RUN, OK_NEEDS)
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
    assert mutation.merge(frags, pf, RUN, OK_NEEDS) == single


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
            mutation.merge(frags, pf, RUN, OK_NEEDS)
        assert why


def test_merge_rejects_an_unreadable_report_and_a_plan_from_another_run(two_shards):
    plan, pf, frags = two_shards
    (frags / "x").mkdir(parents=True)
    (frags / "x" / "s.json").write_text("{")
    with pytest.raises(mutation.GateError, match="unreadable"):
        mutation.merge(frags, pf, RUN, OK_NEEDS)
    for other in ("124.1", "123.0"):  # another run; an attempt before the plan's
        with pytest.raises(mutation.GateError, match="from run 123.1"):
            mutation.merge(frags, pf, other, OK_NEEDS)
    with pytest.raises(mutation.GateError, match="--run"):
        mutation.merge(frags, pf, "123", OK_NEEDS)


def test_merge_accepts_the_plan_after_re_run_failed_jobs(two_shards):
    """Re-running failed jobs keeps the plan job's attempt-1 plan; the merge runs at 2."""
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    put(frags, 1, fragment(plan, 1))
    assert mutation.merge(frags, pf, "123.2", OK_NEEDS)
    put(frags, 1, fragment(plan, 1, run="123.2"))  # a report claiming another attempt
    with pytest.raises(mutation.GateError, match="another plan or run"):
        mutation.merge(frags, pf, "123.2", OK_NEEDS)


def test_same_run():
    assert mutation.same_run("5.1", "5.1") and mutation.same_run("5.1", "5.3")
    assert not mutation.same_run("5.2", "5.1") and not mutation.same_run("6.1", "5.1")
    assert not mutation.same_run(None, "5.1") and not mutation.same_run("5", "5.1")


def test_merge_rejects_a_plan_whose_counts_its_shards_dont_hold(two_shards):
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    put(frags, 1, fragment(plan, 1))
    assert mutation.merge(frags, pf, RUN, OK_NEEDS)
    lying = json.loads(pf.read_text())
    lying["packages"]["gateway"]["mutants"] = 4
    with pytest.raises(mutation.GateError, match="once each"):
        mutation.merge(frags, write(pf, lying), RUN, OK_NEEDS)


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
        ([], 2, "doesn't name"),
        ({"mutation-plan": "x", "mutation-shard": {"result": "success"}}, 2, "plan job"),
    ],
)
def test_check_needs_fails_closed(needs, shards, match):
    with pytest.raises(mutation.GateError, match=match):
        mutation.check_needs(needs, shards)


def test_check_needs_passes():
    mutation.check_needs(OK_NEEDS, 3)
    skipped = {**OK_NEEDS, "mutation-shard": {"result": "skipped"}}
    mutation.check_needs(skipped, 0)


def test_main_merge(two_shards, monkeypatch, capsys):
    plan, pf, frags = two_shards
    put(frags, 0, fragment(plan, 0))
    s1 = {p: counts(survived=len(ns), total=len(ns)) for p, ns in plan["shards"][1].items()}
    put(frags, 1, fragment(plan, 1, s1))
    argv = ["--merge", str(frags), "--plan-file", str(pf), "--run", RUN]
    monkeypatch.setenv("NEEDS", json.dumps(OK_NEEDS))
    assert mutation.main(argv) == 1  # half survived: below 75 %
    out = capsys.readouterr().out
    assert "node: mutation score" in out and "below 75 %" in out
    monkeypatch.setenv("NEEDS", "not json")
    assert mutation.main(argv) == 1
    assert "NEEDS" in capsys.readouterr().out
    assert mutation.main(["--merge", str(frags)]) == 1


def test_main_merge_with_nothing_to_mutate(tmp_path, monkeypatch, capsys):
    skipped = json.dumps({**OK_NEEDS, "mutation-shard": {"result": "skipped"}})
    monkeypatch.setenv("NEEDS", skipped)
    empty = write(tmp_path / "plan.json", plan_of({}, 0))
    argv = ["--merge", str(tmp_path / "none"), "--plan-file", str(empty), "--run", RUN]
    assert mutation.main(argv) == 0
    assert mutation.NOTHING_CHANGED in capsys.readouterr().out
    no_code = write(tmp_path / "plan2.json", plan_of({"node": []}, 0))
    argv[3] = str(no_code)
    assert mutation.main(argv) == 0
    assert "no mutable code" in capsys.readouterr().out


def test_main_needs_a_mode():
    assert mutation.main([]) == 1


def test_main_rejects_score_with_base(tmp_path, capsys):
    """Overseer F5: --score with --base is an error, as in the one-machine CLI."""
    assert mutation.main(["--score", str(tmp_path / "x.json"), "--base", "0" * 40]) == 1
    assert "not both" in capsys.readouterr().out
