"""tools/ci/test_quality_types.py: the type check and flake guard over changed tests (#392)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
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
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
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
    assert tq.changed_tests(changed, base, head) == [
        "tests/test_x.py::test_b",
        "tests/test_x.py::TestK::test_m",
    ]


def test_changed_tests_compares_a_renamed_file_with_its_old_path(repo: Path) -> None:
    base = commit(repo, {"tests/test_old.py": BODY}, "base")
    git(repo, "mv", "tests/test_old.py", "tests/test_new.py")
    head = commit(
        repo, {"tests/test_new.py": BODY + "\n\ndef test_c() -> None:\n    assert 3\n"}, "head"
    )
    changed = tq.changed_files(base, head)
    assert tq.changed_tests(changed, base, head) == ["tests/test_new.py::test_c"]


def test_type_failures_allow_up_to_the_base_count() -> None:
    changed: dict[str, str | None] = {"tests/test_n.py": "tests/test_o.py", "tests/test_a.py": None}
    found: Counter[tuple[str, str]] = Counter(
        {
            ("tests/test_n.py", "Missing return"): 2,
            ("tests/test_n.py", "Other"): 1,
            ("tests/test_a.py", "Missing return"): 1,
        }
    )
    base = {"tests/test_o.py\tMissing return": 2, "tests/test_a.py\tMissing return": 5}
    failures = tq.type_failures(changed, found, base)
    assert len(failures) == 1
    assert "Other" in failures[0] and failures[0].endswith("(1 new)")
    found[("tests/test_n.py", "Missing return")] = 3
    assert len(tq.type_failures(changed, found, base)) == 2


def test_baseline_growth_flags_a_new_or_raised_entry_and_not_a_rollout() -> None:
    base = {"a\tm": 2}
    assert tq.baseline_growth({"a\tm": 2}, base) == []
    assert tq.baseline_growth({"a\tm": 1}, base) == []
    assert len(tq.baseline_growth({"a\tm": 3, "b\tm": 1}, base)) == 2
    assert tq.baseline_growth({"a\tm": 3}, None) == []


def test_encode_and_decode_round_trip() -> None:
    counts: Counter[tuple[str, str]] = Counter({("tests/t.py", "msg: with colon"): 4})
    assert tq.decode(tq.encode(counts)) == counts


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
    assert written and all(k.startswith("tests/test_x.py\t") for k in written)
    assert tq.main(["--write-baseline"]) == 1
