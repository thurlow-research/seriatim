"""tools/ci/test_quality_types.py: the type check and flake guard over changed tests (#392)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "ci" / "test_quality_types.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("test_quality_types", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tq = load()


def git(repo: Path, *args: str) -> str:
    # No user, system or command-scope configuration (a signing default, say) reaches the fixture.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        + ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        env=env,
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    return r.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git(tmp_path, "init", "-q")
    monkeypatch.setattr(tq, "ROOT", tmp_path)
    return tmp_path


MSG = 'Argument 1 to "f" has incompatible type "int"; expected "str"  [arg-type]'
BODY = "def test_a() -> None:\n    assert 1\n\n\ndef test_b() -> None:\n    assert 2\n"


def test_changed_files_reports_added_modified_and_renamed_tests(repo: Path) -> None:
    base = commit(
        repo,
        {"tests/test_old.py": BODY, "tests/test_keep.py": BODY, "src/mod.py": "x = 1\n"},
        "base",
    )
    git(repo, "mv", "tests/test_old.py", "tests/test_new.py")
    head = commit(
        repo,
        {
            "tests/test_keep.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n",
            "tests/test_added.py": "def test_z() -> None:\n    assert 9\n",
            "src/mod.py": "x = 2\n",
            "notes.py": "y = 1\n",
        },
        "head",
    )
    assert tq.changed_files(base, head) == {
        "tests/test_new.py": "tests/test_old.py",
        "tests/test_keep.py": "tests/test_keep.py",
        "tests/test_added.py": None,
    }


def test_changed_tests_selects_new_and_edited_functions_only(repo: Path) -> None:
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    edited = BODY.replace("assert 2", "assert 20") + (
        "\n\nclass TestK:\n    def test_m(self) -> None:\n        assert 5\n"
    )
    head = commit(repo, {"tests/test_x.py": edited}, "head")
    changed = tq.changed_files(base, head)
    assert tq.changed_tests(changed, base, head) == (
        ["tests/test_x.py::test_b", "tests/test_x.py::TestK::test_m"],
        [],
    )


def test_changed_tests_compares_a_renamed_file_with_its_old_path(repo: Path) -> None:
    base = commit(repo, {"tests/test_old.py": BODY}, "base")
    git(repo, "mv", "tests/test_old.py", "tests/test_new.py")
    head = commit(
        repo, {"tests/test_new.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n"}, "head"
    )
    changed = tq.changed_files(base, head)
    assert tq.changed_tests(changed, base, head) == (["tests/test_new.py::test_c"], [])


def key(path: str, message: str) -> tuple[str, str]:
    return (path, message)


def test_type_failures_judge_each_diagnostic_under_the_old_path() -> None:
    changed: dict[str, str | None] = {"tests/test_n.py": "tests/test_o.py", "tests/test_a.py": None}
    found = Counter({key("tests/test_n.py", "Missing return"): 2, key("tests/test_a.py", "X"): 1})
    base = Counter({key("tests/test_o.py", "Missing return"): 2, key("tests/test_a.py", "Y"): 5})
    failures = tq.type_failures(changed, found, base)
    assert len(failures) == 1 and "tests/test_a.py" in failures[0] and "1 more" in failures[0]
    found[key("tests/test_n.py", "Missing return")] = 3
    assert len(tq.type_failures(changed, found, base)) == 2


def test_a_different_error_of_the_same_count_is_a_new_error() -> None:
    """F1: a tuple passed to a `str` parameter must not hide behind an old assignment error."""
    changed: dict[str, str | None] = {"tests/t.py": "tests/t.py"}
    base = Counter({key("tests/t.py", "Incompatible types in assignment"): 1})
    found = Counter({key("tests/t.py", 'Argument 1 to "f" has incompatible type'): 1})
    assert len(tq.type_failures(changed, found, base)) == 1


def test_baseline_growth_judges_each_diagnostic_and_not_a_rollout() -> None:
    base = Counter({key("a", "m"): 2})
    assert tq.baseline_growth(Counter({key("a", "m"): 2}), base, {}) == []
    assert tq.baseline_growth(Counter({key("a", "m"): 1}), base, {}) == []
    assert len(tq.baseline_growth(Counter({key("a", "other"): 2}), base, {})) == 1
    assert len(tq.baseline_growth(Counter({key("a", "m"): 3}), base, {})) == 1
    assert len(tq.baseline_growth(Counter({key("b", "m"): 1}), base, {})) == 1
    assert tq.baseline_growth(Counter({key("b", "m"): 2}), base, {"b": "a"}) == []
    assert tq.baseline_growth(Counter({key("a", "m"): 3}), None, {}) == []


def test_stale_baseline_wants_exactly_what_mypy_reports_and_a_rename_to_move_entries() -> None:
    changed: dict[str, str | None] = {"tests/new.py": "tests/old.py", "tests/k.py": "tests/k.py"}
    found = Counter({key("tests/new.py", "m"): 1})
    moved = Counter({key("tests/new.py", "m"): 1})
    assert tq.stale_baseline(changed, found, moved) == []
    # F10: k.py was fixed, but its allowance stays
    assert len(tq.stale_baseline(changed, found, moved + Counter({key("tests/k.py", "z"): 1}))) == 1
    # F8: the entry still sits under the old path
    left = Counter({key("tests/old.py", "m"): 1})
    assert len(tq.stale_baseline(changed, found, left)) == 2
    both = moved + left
    assert len(tq.stale_baseline(changed, found, both)) == 1


def test_a_fixed_error_cannot_come_back_under_its_old_allowance(repo: Path) -> None:
    """F10: a two-change regression."""
    err = "def f(x: str) -> str:\n    return x\n\n\ndef test_a() -> None:\n    f(1)\n"
    ok = err.replace("f(1)", 'f("1")')
    rel = tq.BASELINE_REL
    baseline = {"tests/test_x.py": {"x": 1}}
    base = commit(repo, {"tests/test_x.py": err, rel: json.dumps(baseline)}, "base")
    fixed = commit(repo, {"tests/test_x.py": ok}, "fixed but the allowance stays")
    assert tq.main(["--base", base, "--head", fixed]) == 1
    cleaned = commit(repo, {rel: "{}"}, "allowance retired")
    assert tq.main(["--base", base, "--head", cleaned]) == 0
    again = commit(repo, {"tests/test_x.py": err}, "the error comes back")
    assert tq.main(["--base", cleaned, "--head", again]) == 1


def test_encode_and_decode_round_trip_even_with_a_tab_in_the_path() -> None:
    counts = Counter({("tests/t.py", "msg: with colon"): 4, ("tests/a\tb.py", "m\tm"): 1})
    assert tq.decode(tq.encode(counts), "t") == counts


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"a": 1},
        {"a": []},
        {"a": {"b": -7}},
        {"a": {"b": 0}},
        {"a": {"b": 1.5}},
        {"a": {"b": "1"}},
        {"a": {"b": True}},
    ],
)
def test_decode_rejects_a_malformed_baseline_with_a_clear_error(bad: object) -> None:
    with pytest.raises(SystemExit) as exc:
        tq.decode(bad, "head")
    assert isinstance(exc.value.code, str)
    assert exc.value.code != ""


def test_mypy_counts_sees_a_call_outside_a_functions_contract(repo: Path) -> None:
    (repo / "tests").mkdir()
    bad = "def f(x: str) -> str:\n    return x\n\n\ndef test_a() -> None:\n    f((1, 2))\n"
    (repo / "tests" / "test_bad.py").write_text(bad, encoding="utf-8")
    (repo / "tests" / "test_good.py").write_text(bad.replace("(1, 2)", '"s"'), encoding="utf-8")
    counts = tq.mypy_counts(["tests/test_bad.py", "tests/test_good.py"])
    assert [(p, n) for (p, _), n in counts.items()] == [("tests/test_bad.py", 1)]
    assert tq.mypy_counts([]) == Counter()


def test_flake_guard_passes_a_stable_test_and_fails_a_flaky_one(
    repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    (repo / "tests").mkdir()
    counter = tmp_path_factory.mktemp("count") / "n.txt"
    counter.write_text("0")
    flaky = (
        "from pathlib import Path\n\n\ndef test_flaky() -> None:\n"
        f"    p = Path({str(counter)!r})\n    n = int(p.read_text()) + 1\n"
        "    p.write_text(str(n))\n    assert n < 3\n"
    )
    (repo / "tests" / "test_flaky.py").write_text(flaky, encoding="utf-8")
    (repo / "tests" / "test_stable.py").write_text(BODY, encoding="utf-8")
    assert tq.flake_failures([]) == []
    assert tq.flake_failures(["tests/test_stable.py::test_a"]) == []
    failures = tq.flake_failures(["tests/test_flaky.py::test_flaky"])
    assert len(failures) == 1 and "run 3 of 3" in failures[0]
    assert counter.read_text() == "3"


def test_main_fails_on_a_new_type_error_and_passes_a_clean_change(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    clean = commit(repo, {"tests/test_y.py": BODY}, "clean")
    assert tq.main(["--base", base, "--head", clean]) == 0
    broken = BODY + "\n\ndef test_c() -> None:\n    int('1', 'x', 'y')\n"
    bad = commit(repo, {"tests/test_y.py": broken}, "bad")
    assert tq.main(["--base", base, "--head", bad]) == 1
    assert "mypy:" in capsys.readouterr().out


def test_write_baseline_refuses_to_overwrite(repo: Path) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text(
        "def f(x: str) -> None:\n    pass\n\n\nf(1)\n", encoding="utf-8"
    )
    target = repo / tq.BASELINE_REL
    assert tq.main(["--write-baseline"]) == 0
    written = json.loads(target.read_text(encoding="utf-8"))
    assert list(written) == ["tests/test_x.py"] and written["tests/test_x.py"]
    assert tq.main(["--write-baseline"]) == 1


def test_changed_tests_skips_behaviour_files_and_classes_pytest_does_not_collect(
    repo: Path,
) -> None:
    helper = "class Harness:\n    def test_x(self) -> None:\n        assert 1\n"
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    head = commit(
        repo,
        {
            "tests/behaviour/test_p.py": BODY,
            "tests/test_h.py": helper
            + "\n\nclass TestOk:\n    def test_y(self) -> None:\n        assert 1\n",
        },
        "head",
    )
    changed = tq.changed_files(base, head)
    assert tq.changed_tests(changed, base, head) == (["tests/test_h.py::TestOk::test_y"], [])
    assert tq.changed_tests(changed, base, head, behaviour=True) == (
        ["tests/behaviour/test_p.py::test_a", "tests/behaviour/test_p.py::test_b"],
        [],
    )


def test_changed_tests_reports_a_file_with_a_syntax_error(repo: Path) -> None:
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    head = commit(repo, {"tests/test_x.py": "def test_a(:\n"}, "head")
    ids, failures = tq.changed_tests(tq.changed_files(base, head), base, head)
    assert ids == []
    assert len(failures) == 1


def test_a_broken_old_file_makes_every_test_new(repo: Path) -> None:
    base = commit(repo, {"tests/test_x.py": "def test_a(:\n"}, "base")
    head = commit(repo, {"tests/test_x.py": BODY}, "head")
    assert tq.changed_tests(tq.changed_files(base, head), base, head)[0] == [
        "tests/test_x.py::test_a",
        "tests/test_x.py::test_b",
    ]


def test_changed_files_reads_quoted_and_tabbed_names_and_a_rename(repo: Path) -> None:
    base = commit(repo, {"tests/test_old.py": BODY, "tests/test_a.py": BODY}, "base")
    git(repo, "mv", "tests/test_old.py", "tests/test_café.py")
    head = commit(
        repo,
        {
            "tests/test_a.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n",
        },
        "head",
    )
    changed = tq.changed_files(base, head)
    assert changed == {
        "tests/test_café.py": "tests/test_old.py",
        "tests/test_a.py": "tests/test_a.py",
    }
    ids, failures = tq.changed_tests(changed, base, head)
    assert failures == [] and ids == ["tests/test_a.py::test_c"]


@pytest.mark.skipif(sys.platform == "win32", reason="a tab is not allowed in a Windows file name")
def test_changed_files_keeps_a_tab_in_a_name(repo: Path) -> None:
    base = commit(repo, {"tests/test_a.py": BODY}, "base")
    head = commit(repo, {"tests/test_t\tab.py": BODY}, "head")
    changed = tq.changed_files(base, head)
    assert changed == {"tests/test_t\tab.py": None}
    assert tq.changed_tests(changed, base, head)[0][0] == "tests/test_t\tab.py::test_a"


def test_test_sources_read_a_bom_and_a_coding_declaration() -> None:
    assert set(tq.test_sources(b"\xef\xbb\xbf" + BODY.encode())) == {"test_a", "test_b"}
    latin = "# -*- coding: latin-1 -*-\ndef test_é() -> None:\n    assert 1\n".encode("latin-1")
    assert set(tq.test_sources(latin)) == {"test_é"}


def test_test_sources_reach_tests_under_if_try_and_with() -> None:
    src = (
        "import sys\n"
        "if sys.platform == 'linux':\n    def test_a() -> None:\n        assert 1\n"
        "else:\n    def test_a() -> None:\n        assert 2\n"
        "try:\n    pass\nexcept ImportError:\n    def test_b() -> None:\n        assert 1\n"
        "with open(__file__):\n    def test_c() -> None:\n        assert 1\n"
        "class TestK:\n    if True:\n        def test_d(self) -> None:\n            assert 1\n"
    )
    out = tq.test_sources(src.encode())
    assert set(out) == {"test_a", "test_b", "test_c", "TestK::test_d"}
    assert out["test_a"].count("FunctionDef") == 2


def test_a_test_under_a_platform_if_is_selected(repo: Path) -> None:
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    cond = BODY + "\n\nif True:\n\n    def test_p() -> None:\n        assert 1\n"
    head = commit(repo, {"tests/test_x.py": cond}, "head")
    ids, _ = tq.changed_tests(tq.changed_files(base, head), base, head)
    assert ids == ["tests/test_x.py::test_p"]


def test_main_uses_the_base_baseline_and_rejects_a_head_baseline_that_grows(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    typed = "def f(x: str) -> str:\n    return x\n\n\ndef test_a() -> None:\n    f(1)\n"
    entry = json.dumps({"tests/test_x.py": {MSG: 1}})
    base = commit(repo, {"tests/test_x.py": typed, tq.BASELINE_REL: entry}, "base")
    same = commit(
        repo, {"tests/test_x.py": typed + "\n\ndef test_b() -> None:\n    assert 1\n"}, "same"
    )
    assert tq.main(["--base", base, "--head", same]) == 0
    worse = typed + "\n\ndef test_c() -> None:\n    f(2)\n"
    own = commit(
        repo,
        {
            "tests/test_x.py": worse,
            tq.BASELINE_REL: json.dumps({"tests/test_x.py": {MSG: 5}}),
        },
        "own allowance",
    )
    assert tq.main(["--base", base, "--head", own]) == 1
    out = capsys.readouterr().out
    assert "more" in out and "grew" in out


def test_mypy_output_with_column_numbers_configured_is_still_read(repo: Path) -> None:
    (repo / "pyproject.toml").write_text(
        "[tool.mypy]\nshow_column_numbers = true\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    bad = "def f(x: str) -> str:\n    return x\n\n\nf(1)\n"
    (repo / "tests" / "test_c.py").write_text(bad, encoding="utf-8")
    assert sum(tq.mypy_counts(["tests/test_c.py"]).values()) == 1


def test_flake_guard_needs_a_pass_for_every_selected_case(repo: Path) -> None:
    """F3: one passing and one skipped case is not two passes."""
    (repo / "tests").mkdir()
    body = (
        "import pytest\n\n\ndef test_p() -> None:\n    assert 1\n\n\n"
        "@pytest.mark.skip(reason='elsewhere')\ndef test_s() -> None:\n    assert 1\n\n\n"
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_m(n: int) -> None:\n    assert n\n"
    )
    (repo / "tests" / "test_s.py").write_text(body, encoding="utf-8")
    assert tq.flake_failures(["tests/test_s.py::test_p", "tests/test_s.py::test_m"]) == []
    failures = tq.flake_failures(["tests/test_s.py::test_p", "tests/test_s.py::test_s"])
    assert len(failures) == 1 and "test_s.py::test_s" in failures[0] and "run 1 of 3" in failures[0]


def test_unpassed_and_extra_cases_are_read_from_the_verbose_report() -> None:
    out = (
        "tests/a.py::test_x[1] PASSED [ 33%]\ntests/a.py::test_x[2] SKIPPED (why) [ 66%]\n"
        "tests/a.py::T::y PASSED [100%]\n"
    )
    assert tq.unpassed(["tests/a.py::test_x[1]", "tests/a.py::T::y"], out) == []
    assert tq.extra_cases(["tests/a.py::test_x[1]", "tests/a.py::T::y"], out) == [
        "tests/a.py::test_x[2]"
    ]
    assert tq.unpassed(["tests/a.py::test_x[1]", "tests/a.py::test_x[2]"], out) == [
        "tests/a.py::test_x[2]"
    ]
    assert tq.unpassed(["tests/a.py::test_gone"], "") == ["tests/a.py::test_gone"]


def test_a_repeat_run_with_an_extra_skipped_case_is_not_the_same_test_passing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: collection that differs between invocations fails, even with exit status 0."""
    (repo / "tests").mkdir()
    body = (
        "import os\nimport pytest\n\nN = int(open(os.environ['COUNT_FILE']).read())\n\n\n"
        "@pytest.mark.parametrize('n', range(N))\n"
        "def test_m(n: int) -> None:\n    if n:\n        pytest.skip('x')\n"
    )
    (repo / "tests" / "test_m.py").write_text(body, encoding="utf-8")
    count = repo / "count.txt"
    count.write_text("1")
    monkeypatch.setenv("COUNT_FILE", str(count))
    real = tq.run
    calls: list[int] = []

    def grow(args: list[str], env: dict[str, str] | None = None, timeout: float | None = None):  # type: ignore[no-untyped-def]
        if "--collect-only" not in args:
            calls.append(1)
            count.write_text("2")  # the runs see one more case than the collection did
        return real(args, env, timeout)

    monkeypatch.setattr(tq, "run", grow)
    failures = tq.flake_failures(["tests/test_m.py::test_m"])
    assert len(failures) == 1 and "test_m[1]" in failures[0] and "run 1 of 3" in failures[0]


@pytest.mark.skipif(sys.platform == "win32", reason="a colon is not allowed in a Windows file name")
def test_a_colon_in_a_file_name_is_read_and_an_unreadable_error_fails(repo: Path) -> None:
    """F1: mypy's `path:line: error:` with a colon in the path still counts; a line the parser
    can't attribute stops the check even beside readable ones."""
    (repo / "tests").mkdir()
    bad = "def f(x: str) -> str:\n    return x\n\n\ndef test_a() -> None:\n    f(1)\n"
    (repo / "tests" / "test_a:b.py").write_text(bad, encoding="utf-8")
    (repo / "tests" / "test_c.py").write_text(bad, encoding="utf-8")
    counts = tq.mypy_counts(["tests/test_a:b.py", "tests/test_c.py"])
    assert sorted(p for (p, _) in counts) == ["tests/test_a:b.py", "tests/test_c.py"]
    match = tq.ERROR_RE.match("a:b.py:3: error: m [x]")
    assert match is not None and match["path"] == "a:b.py"


def test_mypy_counts_stops_on_an_error_line_it_cannot_attribute(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_c.py").write_text("x: int = 'a'\n", encoding="utf-8")
    out = "tests/test_c.py:1: error: bad  [assignment]\ntests/odd.py: error: no line number here\n"
    done = subprocess.CompletedProcess([], 1, out, "")
    monkeypatch.setattr(tq, "run", lambda *a, **k: done)
    with pytest.raises(SystemExit) as exc:
        tq.mypy_counts(["tests/test_c.py"])
    assert out.splitlines()[1] in str(exc.value.code)


def test_a_new_path_pytest_collects_makes_all_its_tests_new(repo: Path) -> None:
    """F3: the old path was a helper pytest does not collect from."""
    base = commit(repo, {"tests/helper.py": BODY}, "base")
    git(repo, "mv", "tests/helper.py", "tests/test_helper.py")
    head = commit(repo, {}, "head")
    changed = tq.changed_files(base, head)
    assert changed == {"tests/test_helper.py": "tests/helper.py"}
    ids, failures = tq.changed_tests(changed, base, head)
    assert failures == [] and ids == [
        "tests/test_helper.py::test_a",
        "tests/test_helper.py::test_b",
    ]


def test_discovery_follows_match_cases_and_testcase_classes() -> None:
    """F4."""
    src = (
        b"import sys\nimport unittest\n\n"
        b"match sys.platform:\n    case _:\n        def test_m() -> None:\n            assert 1\n\n"
        b"class Storage(unittest.TestCase):\n    def test_s(self) -> None:\n        assert 1\n\n"
        b"class TestHeld:\n    def __init__(self) -> None:\n        pass\n"
        b"    def test_h(self) -> None:\n        assert 1\n"
    )
    assert sorted(tq.test_sources(src)) == ["Storage::test_s", "test_m"]


def test_a_collected_test_that_discovery_does_not_know_is_reported(repo: Path) -> None:
    (repo / "tests").mkdir()
    body = (
        "class Base:\n    def test_inherited(self) -> None:\n        assert 1\n\n\n"
        "class TestSub(Base):\n    pass\n"
    )
    (repo / "tests" / "test_i.py").write_text(body, encoding="utf-8")
    changed: dict[str, str | None] = {"tests/test_i.py": None}
    out = tq.undiscovered(changed, False, [])
    assert len(out) == 1 and "TestSub::test_inherited" in out[0]
    (repo / "tests" / "test_i.py").write_text(BODY, encoding="utf-8")
    assert tq.undiscovered(changed, False, []) == []
    assert tq.undiscovered({"tests/behaviour/test_p.py": None}, False, []) == []


def test_a_change_to_a_parametrize_table_selects_the_test(repo: Path) -> None:
    """F6: the decorator's module-level data is part of the test."""
    one = "import pytest\n\nCASES = [1]\n\n\n@pytest.mark.parametrize('n', CASES)\n"
    one += "def test_m(n: int) -> None:\n    assert n\n"
    base = commit(
        repo, {"tests/test_m.py": one + "\n\ndef test_other() -> None:\n    assert 1\n"}, "b"
    )
    head = commit(
        repo,
        {
            "tests/test_m.py": one.replace("[1]", "[1, 2]")
            + "\n\ndef test_other() -> None:\n    assert 1\n"
        },
        "h",
    )
    ids, _ = tq.changed_tests(tq.changed_files(base, head), base, head)
    assert ids == ["tests/test_m.py::test_m"]


def test_mypy_resolves_the_production_package_signatures(repo: Path) -> None:
    """F8: a call into the sidecar package is checked against its real signature, not skipped as
    an untyped import."""
    pkg = repo / "node" / "fakepkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text(
        "def shared(name: str) -> str:\n    return name\n", encoding="utf-8"
    )
    (repo / "tests").mkdir()
    bad = "from fakepkg.mod import shared\n\n\ndef test_a() -> None:\n    shared((1, 2))\n"
    (repo / "tests" / "test_bad.py").write_text(bad, encoding="utf-8")
    counts = tq.mypy_counts(["tests/test_bad.py"])
    assert [m for (_, m) in counts if "[arg-type]" in m], counts


def test_flake_guard_needs_every_case_of_a_parametrised_test_to_pass(repo: Path) -> None:
    (repo / "tests").mkdir()
    body = (
        "import pytest\n\nCASES = [1, pytest.param(2, marks=pytest.mark.skip)]\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\n"
        "def test_m(n: int) -> None:\n    assert n\n"
    )
    (repo / "tests" / "test_m.py").write_text(body, encoding="utf-8")
    failures = tq.flake_failures(["tests/test_m.py::test_m"])
    assert len(failures) == 1 and "test_m[2]" in failures[0]
    assert len(tq.flake_failures(["tests/test_m.py::test_nothing"])) == 1


def test_only_files_pytest_collects_are_selected(repo: Path) -> None:
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    head = commit(
        repo, {"tests/conftest.py": BODY, "tests/helper.py": BODY, "tests/a_test.py": BODY}, "head"
    )
    ids, _ = tq.changed_tests(tq.changed_files(base, head), base, head)
    assert {i.split("::")[0] for i in ids} == {"tests/a_test.py"}


def test_a_syntax_error_stops_before_mypy_and_a_deleted_baseline_fails_the_gate(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = json.dumps({"tests/test_x.py": {MSG: 1}})
    base = commit(repo, {"tests/test_x.py": BODY, tq.BASELINE_REL: entry}, "base")
    broken = commit(repo, {"tests/test_x.py": "def test_a(:\n"}, "broken")
    assert tq.main(["--base", base, "--head", broken]) == 1
    assert capsys.readouterr().out.startswith("::error file=tests/test_x.py::")
    git(repo, "checkout", "-q", base)
    git(repo, "rm", "-q", tq.BASELINE_REL)
    gone = commit(repo, {"tests/test_y.py": BODY}, "delete the baseline")
    assert tq.main(["--base", base, "--head", gone]) == 1


def test_behaviour_mode_runs_only_the_flake_guard_over_behaviour_tests(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """F4: the PPE's tests get their three runs where the PPE is. Here the marker is applied
    to a stand-in test; the real run is the `ppe` job."""
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["behaviour: x"]\n', encoding="utf-8"
    )
    base = commit(repo, {"tests/test_x.py": BODY}, "base")
    marked = "import pytest\n\n\n@pytest.mark.behaviour\ndef test_b1() -> None:\n    assert 1\n"
    head = commit(repo, {"tests/behaviour/test_p.py": marked, "tests/test_y.py": BODY}, "head")
    assert tq.main(["--base", base, "--head", head, "--behaviour"]) == 0
    assert "1 selected" in capsys.readouterr().out
    unmarked = marked.replace("@pytest.mark.behaviour\n", "")
    head2 = commit(repo, {"tests/behaviour/test_p.py": unmarked}, "head2")
    assert tq.main(["--base", base, "--head", head2, "--behaviour"]) == 1


def test_flake_guard_reports_a_hung_run(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "tests").mkdir()
    hang = "import time\n\n\ndef test_hang() -> None:\n    time.sleep(30)\n"
    (repo / "tests" / "test_hang.py").write_text(hang, encoding="utf-8")
    monkeypatch.setattr(tq, "RUN_TIMEOUT", 1)  # collection keeps its own limit
    failures = tq.flake_failures(["tests/test_hang.py::test_hang"])
    assert len(failures) == 1 and "run 1 of 3" in failures[0]


def test_a_call_into_the_real_sidecar_package_is_checked_against_its_signature(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """F8, with the repo's own function: #325's motivating tuple-for-str call is an `arg-type`
    error, where it was an `import-untyped` one before the package was on the path."""
    real_root = TOOL.parents[2]
    monkeypatch.setattr(tq, "ROOT", real_root)
    bad = (
        "from seriatim_node.num_ctx import shared_name\n\n\n"
        "def test_a() -> None:\n    shared_name((1, 2))\n"
    )
    target = tmp_path / "test_scratch.py"  # outside the source tree: a read-only checkout is fine
    target.write_text(bad, encoding="utf-8")
    counts = tq.mypy_counts([str(target)])
    messages = [m for (_, m) in counts]
    assert any("[arg-type]" in m for m in messages), messages
    assert not any("import-untyped" in m for m in messages), messages


def test_class_level_and_pytestmark_parametrize_data_are_part_of_each_method() -> None:
    def src(table: str) -> bytes:
        return (
            "import pytest\n\nC = "
            + table
            + "\npytestmark = pytest.mark.skipif(len(C) > 9, reason='x')\n"
            "\n\n@pytest.mark.parametrize('n', C)\nclass TestX:\n"
            "    def test_m(self, n: int) -> None:\n"
            "        assert n\n"
        ).encode()

    assert tq.test_sources(src("[1]")) != tq.test_sources(src("[1, 0]"))
    aug = (
        b"import pytest\n\nC = [1]\nC += [2]\n\n\n@pytest.mark.parametrize('n', C)\n"
        b"def test_m(n: int) -> None:\n    assert n\n"
    )
    assert tq.test_sources(aug) != tq.test_sources(aug.replace(b"[2]", b"[3]"))


def test_a_collection_that_crashes_is_reported(repo: Path) -> None:
    (repo / "tests").mkdir()
    (repo / "tests" / "test_broken.py").write_text("import not_a_module_here\n", encoding="utf-8")
    assert len(tq.undiscovered({"tests/test_broken.py": None}, False, [])) == 1


def test_flipping_a_condition_that_adds_a_test_selects_it(repo: Path) -> None:
    """Round 3 F1: the test's own code is unchanged, the `if` above it is not."""

    def selected(before: str, after: str) -> list[str]:
        tail = "    def test_new() -> None:\n        assert 1\n"
        base = commit(repo, {"tests/test_g.py": before + tail}, "b")
        head = commit(repo, {"tests/test_g.py": after + tail}, "h")
        ids: list[str] = tq.changed_tests(tq.changed_files(base, head), base, head)[0]
        return ids

    assert selected("FLAG = False\n\nif FLAG:\n", "FLAG = True\n\nif FLAG:\n") == [
        "tests/test_g.py::test_new"
    ]
    assert selected(
        "import sys\n\nif sys.maxsize < 0:\n", "import sys\n\nif sys.maxsize > 0:\n"
    ) == ["tests/test_g.py::test_new"]


def test_an_in_place_update_of_a_parametrize_table_selects_the_test(repo: Path) -> None:
    """Round 3 F2: `CASES.append(2)` is part of the table."""
    src = (
        "import pytest\n\nCASES = [1]\nCASES.append({})\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_m(n: int) -> None:\n    assert n\n"
    )
    base = commit(repo, {"tests/test_m.py": src.format(2)}, "b")
    head = commit(repo, {"tests/test_m.py": src.format(3)}, "h")
    ids, _ = tq.changed_tests(tq.changed_files(base, head), base, head)
    assert ids == ["tests/test_m.py::test_m"]


def test_a_result_word_inside_a_parameter_id_is_part_of_the_id() -> None:
    """Round 3 F3."""
    case = "tests/a.py::test_report[label PASSED extra]"
    out = f"{case} PASSED [100%]\n"
    assert tq.unpassed([case], out) == []
    assert tq.extra_cases([case], out) == []
    skipped = f"{case} SKIPPED (why) [100%]\n"
    assert tq.unpassed([case], skipped) == [case]


@pytest.mark.skipif(
    sys.platform == "win32", reason="a line separator is not allowed in a Windows name"
)
def test_a_line_separator_in_a_file_name_does_not_hide_its_error(repo: Path) -> None:
    """Round 3 F4: `splitlines` breaks at U+2028; mypy's report must stay whole."""
    (repo / "tests").mkdir()
    name = "tests/test_a\u2028b.py"
    (repo / name).write_text("x: int = 'a'\n", encoding="utf-8")
    counts = tq.mypy_counts([name])
    assert sum(counts.values()) == 1 and next(iter(counts))[0] == name


def test_the_typed_test_helpers_are_resolved_for_a_test_that_imports_them(repo: Path) -> None:
    """Round 3 F6: `from harness import exchange_body` is checked against the real signature."""
    helpers = repo / "tests" / "node"
    helpers.mkdir(parents=True)
    (helpers / "harness.py").write_text(
        "def exchange_body(text: str) -> str:\n    return text\n", encoding="utf-8"
    )
    (helpers / "test_h.py").write_text(
        "from harness import exchange_body\n\n\ndef test_a() -> None:\n    exchange_body((1, 2))\n",
        encoding="utf-8",
    )
    messages = [m for (_, m) in tq.mypy_counts(["tests/node/test_h.py"])]
    assert any("[arg-type]" in m for m in messages), messages
    assert not any("import-not-found" in m for m in messages), messages


def test_guards_in_with_match_and_try_and_other_in_place_updates_select_the_test(
    repo: Path,
) -> None:
    """Self-review: every guard form and in-place table update the SPEC names, one by one."""

    def selected(before: str, after: str) -> list[str]:
        base = commit(repo, {"tests/test_g.py": before}, "b")
        head = commit(repo, {"tests/test_g.py": after}, "h")
        ids: list[str] = tq.changed_tests(tq.changed_files(base, head), base, head)[0]
        return ids

    test = "    def test_new() -> None:\n        assert 1\n"
    one = ["tests/test_g.py::test_new"]
    assert (
        selected("import os\n\nwith os.devnull:\n" + test, "import os\n\nwith os.name:\n" + test)
        == one
    )
    deep = "        def test_new() -> None:\n            assert 1\n"
    match = "X = {}\n\nmatch X:\n    case 1:\n" + deep
    assert selected(match.format(1), match.format(2)) == one
    handler = "try:\n    import {}\nexcept ImportError:\n" + test
    assert selected(handler.format("json"), handler.format("nope_x")) == one
    table = (
        "import pytest\n\nCASES = [1]\n{}\n\n\n@pytest.mark.parametrize('n', CASES)\n"
        "def test_new(n: int) -> None:\n    assert n\n"
    )
    assert selected(table.format("del CASES[0]"), table.format("del CASES[1]")) == one
    keyed = "T = {{'k': [1]}}\nCASES = T['k']\nT['k'].append({})"
    assert selected(table.format(keyed.format(2)), table.format(keyed.format(3))) == one
    loop = "EXTRA = [{}]\nfor c in EXTRA:\n    CASES.append(c)"
    assert selected(table.format(loop.format(2)), table.format(loop.format(0))) == one
    # A skip call inside another test's body is not data: the untouched test stays unselected.
    two = (
        "import pytest\n\n\n@pytest.mark.parametrize('n', [1])\ndef test_a(n: int) -> None:\n"
        "    assert n\n\n\ndef test_b() -> None:\n    pytest.skip('{}')\n"
    )
    assert selected(two.format("x"), two.format("y")) == ["tests/test_g.py::test_b"]


def test_a_test_file_name_with_a_line_break_fails_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """git's NUL-delimited diff is stubbed: Windows can't create a file name with a CR."""
    monkeypatch.setattr(tq, "git", lambda *a, **k: "A\0tests/test_a\rb.py\0")
    with pytest.raises(SystemExit) as exc:
        tq.changed_files("b", "h")
    assert "line break" in str(exc.value.code)


def test_a_collection_that_exits_nonzero_is_not_a_reference_set(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 F7: the node id is printed, but pytest exited 3."""
    printed = subprocess.CompletedProcess([], 3, "tests/test_a.py::test_a\n", "internal error")
    monkeypatch.setattr(tq, "run", lambda *a, **k: printed)
    failures = tq.flake_failures(["tests/test_a.py::test_a"])
    assert len(failures) == 1
    assert "collecting the tests failed" in failures[0]  # quality-ok: diagnostic text #392
    assert "exit 3" in failures[0]


def _run_main(repo: Path, base: str, head: str, *extra: str) -> int:
    return int(tq.main(["--base", base, "--head", head, *extra]))


def test_moving_a_test_between_the_arms_of_an_if_selects_it(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 4 F1: the body and the condition are unchanged; only the arm that collects it is."""
    arms = "FLAG = False\n\nif FLAG:\n{}else:\n{}"
    test = "    def test_new() -> None:\n        assert 1\n"
    base = commit(repo, {"tests/test_g.py": arms.format(test, "    pass\n")}, "b")
    head = commit(repo, {"tests/test_g.py": arms.format("    pass\n", test)}, "h")
    assert _run_main(repo, base, head) == 0
    assert "1 selected" in capsys.readouterr().out


def test_a_guarded_or_class_scope_table_update_that_adds_a_case_selects_the_test(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 4 F2: the added cases come from a flag, or from a table in a class."""
    guarded = (
        "import pytest\n\nFLAG = {}\nCASES = [1]\nif FLAG:\n    CASES.append(2)\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_m(n: int) -> None:\n    assert n\n"
    )
    base = commit(repo, {"tests/test_g.py": guarded.format("False")}, "b")
    head = commit(repo, {"tests/test_g.py": guarded.format("True")}, "h")
    assert _run_main(repo, base, head) == 0
    assert "1 selected" in capsys.readouterr().out
    klass = (
        "import pytest\n\n\nclass TestK:\n    CASES = {}\n\n"
        "    @pytest.mark.parametrize('n', CASES)\n"
        "    def test_m(self, n: int) -> None:\n        assert n\n"
    )
    base2 = commit(repo, {"tests/test_k.py": klass.format("[1]")}, "b2")
    head2 = commit(repo, {"tests/test_k.py": klass.format("[1, 2]")}, "h2")
    assert _run_main(repo, base2, head2) == 0
    assert "1 selected" in capsys.readouterr().out


def test_a_node_id_with_a_line_separator_in_its_path_stays_whole() -> None:
    """Round 4 F3: U+2028 is part of a checkout path, not the end of a line."""
    line = "tests/test_a\u2028b.py::test_ok"
    assert tq.case_lines(f"{line}\n\n1 test collected in 0.01s\n") == [line]


@pytest.mark.skipif(sys.platform == "win32", reason="the guard's own regression runs on Linux")
def test_the_flake_guard_runs_a_test_in_a_file_named_with_a_line_separator(repo: Path) -> None:
    name = "tests/test_a\u2028b.py"
    commit(repo, {name: "def test_ok() -> None:\n    assert 1\n"}, "b")
    assert tq.flake_failures([f"{name}::test_ok"]) == []


def test_a_class_with_an_inherited_constructor_is_left_to_pytest(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 4 F4: pytest skips the class, so its method is no node to run."""
    src = (
        "class Base:\n    def __init__(self) -> None:\n        pass\n\n\n"
        "class TestSupport(Base):\n    def test_helper(self) -> None:\n        assert 1\n\n\n"
        "def test_normal() -> None:\n    assert 1\n"
    )
    base = commit(repo, {"tests/test_x.py": BODY}, "b")
    head = commit(repo, {"tests/test_s.py": src}, "h")
    assert _run_main(repo, base, head) == 0
    assert "1 selected" in capsys.readouterr().out


def test_a_spent_budget_fails_the_check_with_its_own_message(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 4 F5: the check as a whole answers to one deadline, not only each run."""
    base = commit(repo, {"tests/test_x.py": BODY}, "b")
    head = commit(
        repo, {"tests/test_x.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n"}, "h"
    )
    assert _run_main(repo, base, head, "--budget", "0.000001") == 1
    assert "::error::" in capsys.readouterr().out
    assert tq.run([sys.executable, "-c", "pass"]).returncode == 0  # the budget did not outlive it


def test_a_typed_helper_next_to_the_test_is_resolved(repo: Path) -> None:
    """Round 4 F8: pytest imports a sibling helper by name, so mypy checks the call against it."""
    folder = repo / "tests" / "tools"
    folder.mkdir(parents=True)
    (folder / "shards.py").write_text(
        "def names(text: str) -> str:\n    return text\n", encoding="utf-8"
    )
    (folder / "test_s.py").write_text(
        "from shards import names\n\n\ndef test_a() -> None:\n    names(1)\n", encoding="utf-8"
    )
    messages = [m for (_, m) in tq.mypy_counts(["tests/tools/test_s.py"])]
    assert any("[arg-type]" in m for m in messages), messages
    assert not any("import-not-found" in m for m in messages), messages


def test_behaviour_tests_that_need_each_other_fail_the_run_alone(repo: Path) -> None:
    """Round 4 F9: the whole selection together passes; the second test alone does not."""
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["behaviour: x"]\n', encoding="utf-8"
    )
    src = (
        "import pytest\n\nSTATE: list[int] = []\n\n\n@pytest.mark.behaviour\n"
        "def test_first() -> None:\n    STATE.append(1)\n\n\n@pytest.mark.behaviour\n"
        "def test_second() -> None:\n    assert STATE\n"
    )
    commit(repo, {"tests/behaviour/test_p.py": src}, "b")
    failures = tq.flake_failures(
        ["tests/behaviour/test_p.py::test_first", "tests/behaviour/test_p.py::test_second"],
        behaviour=True,
    )
    assert len(failures) == 1 and "on its own" in failures[0]


def test_a_class_test_the_marker_expression_deselects_fails_the_check(repo: Path) -> None:
    """Self-review: a marked class in the normal run is collected nowhere, so it can't pass."""
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["behaviour: x"]\n', encoding="utf-8"
    )
    src = (
        "import pytest\n\n\n@pytest.mark.behaviour\nclass TestK:\n"
        "    def test_new(self) -> None:\n        assert 0\n"
    )
    base = commit(repo, {"tests/test_x.py": BODY}, "b")
    head = commit(repo, {"tests/test_k.py": src}, "h")
    assert _run_main(repo, base, head) == 1


def test_a_node_id_keeps_a_bracket_in_its_path() -> None:
    assert tq.test_id("tests/test_[x].py::TestK::test_a[1]") == "tests/test_[x].py::TestK::test_a"


def test_a_class_local_or_helper_filled_table_change_under_a_stable_id_selects_the_test() -> None:
    """Round 5 F1: the explicit id stays, the value behind it changes."""
    klass = (
        "import pytest\n\n\nclass TestK:\n    CASES = [pytest.param({}, id='stable')]\n\n"
        "    @pytest.mark.parametrize('n', CASES)\n    def test_m(self, n: int) -> None:\n"
        "        assert n\n"
    )
    old = tq.test_sources(klass.format(1).encode())
    assert old != tq.test_sources(klass.format(2).encode())
    helper = (
        "import pytest\n\nCASES: list[object] = []\n\n\ndef fill(table: list[object], v: int) -> "
        "None:\n    table.append(pytest.param(v{}, id='stable'))\n\n\nfill(CASES, {})\n\n\n"
        "@pytest.mark.parametrize('n', CASES)\ndef test_m(n: int) -> None:\n    assert n\n"
    )
    first = tq.test_sources(helper.format("", 1).encode())
    assert first != tq.test_sources(helper.format("", 2).encode())  # the call's value
    assert first != tq.test_sources(helper.format(" + 1", 1).encode())  # the helper's body


def test_an_unfiltered_collection_that_fails_fails_the_check(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 5 F2: no answer to "does pytest skip this class?" is not a yes."""
    (repo / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\nmarkers = ["behaviour: x"]\n', encoding="utf-8"
    )
    src = (
        "import pytest\n\n\n@pytest.mark.behaviour\nclass TestK:\n"
        "    def test_new(self) -> None:\n        assert 1\n"
    )
    base = commit(repo, {"tests/test_x.py": BODY}, "b")
    head = commit(repo, {"tests/test_k.py": src}, "h")
    real = tq.collect_files

    def flaky(
        files: list[str], behaviour: bool, cwd: Path | None = None, any_marker: bool = False
    ) -> tuple[list[str], str | None]:
        if any_marker:
            return [], "::error::collection timed out"
        return real(files, behaviour, cwd, any_marker)  # type: ignore[no-any-return]

    monkeypatch.setattr(tq, "collect_files", flaky)
    assert _run_main(repo, base, head) == 1
    assert "collection timed out" in capsys.readouterr().out


def test_blob_reads_and_cleanup_answer_to_the_budget_and_name_their_own_cap(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 5 F3: a spent budget stops a blob read; a cap with no budget is not a budget message;
    one cleanup command timing out does not skip the rest."""
    commit(repo, {"tests/test_o.py": BODY}, "b")
    monkeypatch.setattr(tq, "_DEADLINE", time.monotonic() - 1)
    with pytest.raises(tq.BudgetSpent):
        tq.git_blob("HEAD", "tests/test_o.py")
    monkeypatch.setattr(tq, "_DEADLINE", None)

    def capped(*_a: object, **_k: object) -> bytes:
        raise subprocess.TimeoutExpired(["git", "show"], 60)

    monkeypatch.setattr(tq, "git_blob", capped)
    base = git(repo, "rev-parse", "HEAD")
    head = commit(
        repo, {"tests/test_o.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n"}, "h"
    )
    assert _run_main(repo, base, head) == 1
    out = capsys.readouterr().out
    assert "own time cap" in out and "--budget" not in out  # quality-ok: diagnostic text #392

    monkeypatch.undo()
    real = subprocess.run
    seen: list[str] = []

    def run_cleanup(cmd: list[str], *a: object, **k: object) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "worktree", "remove"]:
            raise subprocess.TimeoutExpired(cmd, 60)
        if cmd[:3] == ["git", "worktree", "prune"]:
            seen.append("prune")
        return real(cmd, *a, **k)  # type: ignore[no-any-return,call-overload]

    monkeypatch.setattr(subprocess, "run", run_cleanup)
    monkeypatch.setattr(tq, "ROOT", repo)
    tq.new_cases({"tests/test_n.py": "tests/test_o.py"}, base, False, [])
    assert seen == ["prune"]


@pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs privileges on Windows")
def test_a_symlink_replaced_by_a_test_file_is_judged_as_an_addition(repo: Path) -> None:
    """Round 5 F4: git reports `T` for a type change at one path."""
    (repo / "tests").mkdir()
    (repo / "tests" / "test_replaced.py").symlink_to("elsewhere")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "link")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "tests" / "test_replaced.py").unlink()
    head = commit(repo, {"tests/test_replaced.py": BODY}, "file")
    assert tq.changed_files(base, head) == {"tests/test_replaced.py": None}


def test_a_test_moved_into_the_suite_from_outside_it_has_all_its_tests_new(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round 5 F5: its old path was never collected by the suite, so nothing in it was old."""
    base = commit(repo, {"tools/test_moved.py": BODY, "tests/test_x.py": BODY}, "b")
    git(repo, "mv", "tools/test_moved.py", "tests/test_moved.py")
    git(repo, "commit", "-q", "-m", "move")
    head = git(repo, "rev-parse", "HEAD")
    assert _run_main(repo, base, head) == 0
    assert "2 selected" in capsys.readouterr().out


def test_a_same_named_helper_is_taken_from_the_tests_own_directory(repo: Path) -> None:
    """Round 5 F6: pytest imports `harness` from the test's directory first."""
    commit(
        repo,
        {
            "tests/node/harness.py": "def f(x: int) -> int:\n    return x\n",
            "tests/tools/harness.py": "def f(x: str) -> str:\n    return x\n",
            "tests/tools/test_h.py": (
                "import harness\n\n\ndef test_a() -> None:\n    harness.f(1)\n"
            ),
        },
        "b",
    )
    messages = [m for (_, m) in tq.mypy_counts(["tests/tools/test_h.py"])]
    assert any("[arg-type]" in m for m in messages), messages


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names can't hold these")
def test_a_file_name_pytest_would_read_as_a_selector_is_refused(repo: Path) -> None:
    """Round 5 F7: `[` and `::` in a name make pytest exit 4 before any test runs."""
    base = commit(repo, {"tests/test_x.py": BODY}, "b")
    for name in ("tests/test_bracket[a.py", "tests/test_double::colon.py"):
        head = commit(repo, {name: BODY}, "h")
        with pytest.raises(SystemExit, match="can't be checked"):
            tq.changed_files(base, head)
        git(repo, "rm", "-q", "--", name)
        git(repo, "commit", "-q", "-m", "drop")


def test_a_case_the_selected_collection_lost_fails_the_guard(repo: Path) -> None:
    """Round 5 F8: the first collection held `[2]`; the one the repeats use does not."""
    commit(repo, {"tests/test_a.py": BODY}, "b")
    failures = tq.flake_failures(
        ["tests/test_a.py::test_a"], expected=["tests/test_a.py::test_a[2]"]
    )
    assert len(failures) == 1 and "lost cases" in failures[0]


def test_head_must_be_the_checked_out_unmodified_tree(repo: Path) -> None:
    """Round 5 F9: discovery reads --head's blobs; mypy and pytest read the working tree."""
    base = commit(repo, {"tests/test_x.py": BODY}, "b")
    older = commit(
        repo, {"tests/test_x.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n"}, "h"
    )
    commit(repo, {"tests/test_x.py": BODY}, "later")
    with pytest.raises(SystemExit, match="checked-out"):
        _run_main(repo, base, older)
    (repo / "tests" / "test_x.py").write_text("changed\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="checked-out"):
        _run_main(repo, base, "HEAD")
