"""Tests for the kill-test screen of the mutkill experiment (#335; experiments/mutkill)."""

from __future__ import annotations

import importlib.util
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


screen = load("mutkill_screen", "experiments/mutkill/screen.py")
quality = load("mutkill_quality", "tools/ci/test_quality.py")

MODULE = "pkg.mod"
SOURCE = """\
import os
LIMIT = 3
LEFT, RIGHT = 1, 2
TABLE: dict[str, int] = {}
if os.name == "nt":
    SEP = ";"
else:
    SEP = ":"
try:
    import extra
except ImportError:
    extra = None

for KEY in ("a",):
    pass

def work():
    global counter
    counter = 1
    local = 2

class Thing:
    attr = 1
"""


def test_module_globals_are_the_names_the_module_assigns() -> None:
    # `extra` is a module or `None`, so it is left to the harness.
    expected = {"LIMIT", "LEFT", "RIGHT", "TABLE", "SEP", "counter", "KEY"}
    assert screen.module_globals(SOURCE) == expected


@pytest.mark.parametrize(
    "line",
    [
        'os.environ.get("MUTANT_UNDER_TEST")',
        "import mutmut",
        'open("mutants/x.py")',
        'Path("mutants")',
        'glob("*.meta")',
        "# reads mutmut state",
        'Path("../mutants").exists()',
        'listdir(b"mutants")',
        'environ["MUTANT_" + "UNDER_TEST"]',
        'environ["MUTANT_UNDER" "_TEST"]',
    ],
)
def test_mutation_internals_are_flagged(line: str) -> None:
    assert screen.internals(f"x = 1\n{line}\n") == [(2, "G1")]


@pytest.mark.parametrize(
    "line", ["obj.metadata = 1", "reply.meta == {}", "# kills the mutants", 'name = "two mutants"']
)
def test_ordinary_text_is_not_mutation_internals(line: str) -> None:
    assert screen.internals(f"{line}\n") == []


@pytest.mark.parametrize(
    "body",
    [
        "from pkg import mod\nmod.LIMIT = 9",
        "from pkg import mod as m\nm.LIMIT += 1",
        "import pkg.mod\npkg.mod.LIMIT = 9",
        "import pkg.mod as m\ndel m.LIMIT",
        "from pkg import mod\nfor mod.LIMIT in range(2): pass",
        "from pkg import mod\nmod.LIMIT, x = 1, 2",
        'from pkg import mod\nsetattr(mod, "LIMIT", 9)',
        'from pkg import mod\nmonkeypatch.setattr(mod, "SEP", "|")',
        '\nmonkeypatch.setattr("pkg.mod.LIMIT", 9)',
        'from pkg import mod\nmonkeypatch.delattr(mod, "LIMIT")',
        '\npatch("pkg.mod.TABLE", {})',
        'from pkg import mod\npatch.object(mod, "LIMIT", 9)',
        "from pkg import mod\npatch.multiple(mod, LIMIT=9)",
        'from pkg import mod\nmod.__dict__["LIMIT"] = 9',
        'from pkg import mod\nvars(mod)["LIMIT"] = 9',
        'from pkg import mod\nmonkeypatch.setitem(mod.__dict__, "LIMIT", 9)',
        'from pkg import mod\npatch.dict(vars(mod), {"LIMIT": 9})',
    ],
)
def test_rebinding_a_module_global_is_flagged(body: str) -> None:
    assert screen.rebinds(body, MODULE, SOURCE) == [(2, "G2")]


@pytest.mark.parametrize(
    "body",
    [
        "from pkg import mod\nm = mod\nm.LIMIT = 9",
        'import sys\nsys.modules["pkg.mod"].LIMIT = 9',
        'import importlib\nm = importlib.import_module("pkg.mod")\nm.LIMIT = 9',
        'from unittest.mock import patch as p\np("pkg.mod.LIMIT", 9)',
        "from pkg import mod\nvars(mod).update(LIMIT=9)",
        'from pkg import mod\nmod.__dict__.update({"LIMIT": 9})',
        'from pkg import mod\nmod.__setattr__("LIMIT", 9)',
        "from pkg import mod\nmonkeypatch.setattr(mod, name, 9)",
        'from pkg import mod\npatch.multiple(mod, **{"LIMIT": 9})',
        'from pkg import mod\nmonkeypatch.setitem(dic=mod.__dict__, name="LIMIT", value=9)',
        'from pkg import mod\nmod.work.__globals__["LIMIT"] = 9',
        'from pkg.mod import work\nwork.__globals__["LIMIT"] = 9',
        "from pkg import mod\nmod.KEY = 9",
        "from pkg import mod\nmod.LIMIT = 9\nfrom pkg import other as mod",
    ],
)
def test_indirect_rebinding_is_flagged(body: str) -> None:
    assert [rule for _, rule in screen.rebinds(body, MODULE, SOURCE)] == ["G2"]


@pytest.mark.parametrize(
    "body",
    [
        "from pkg import mod\nx = mod.LIMIT",
        'from pkg import mod\nmonkeypatch.setattr(mod, "work", fake)',
        'from pkg import mod\nmonkeypatch.setattr(mod.os, "name", "nt")',
        '\npatch("pkg.other.LIMIT", 9)',
        "from pkg import other as mod\nmod.LIMIT = 9",
        "from pkg import mod\nmod.TABLE['a'] = 1",
        'from pkg import mod\nmonkeypatch.setitem(mod.TABLE, "a", 1)',
        "from pkg import mod\nmod.Thing.attr = 2",
        "mod = object()\nmod.LIMIT = 9",
        "from pkg import mod\nbefore = dict(vars(mod))",
        'from pkg import mod\nmonkeypatch.setitem(vars(mod), "work", fake)',
        "from pkg import mod\nvars(mod).update(work=fake)",
    ],
)
def test_other_writes_are_allowed(body: str) -> None:
    assert screen.rebinds(body, MODULE, SOURCE) == []


def test_screen_joins_its_own_rules_with_the_quality_screen() -> None:
    test = """\
from pkg import mod

def test_it():
    mod.LIMIT = 9  # quality-ok: a model may not waive a rule #335
    monkeypatch.setattr(mod, "_hidden", 1)  # quality-ok: nor this one #335
    import mutmut
"""
    found = screen.screen(test, MODULE, SOURCE, quality.scan)
    assert found == [(4, "G2"), (5, "P1"), (6, "G1")]


@pytest.mark.parametrize(
    ("body", "rule"),
    [
        ('assert str(err) == "the limit was exceeded"', "W1"),
        ("thing = Thing.__new__(Thing)", "N1"),
        ("def fake(x):\n    if x is None:\n        raise OSError", "S1"),
    ],
)
def test_screen_applies_the_quality_rules(body: str, rule: str) -> None:
    assert [r for _, r in screen.screen(body, MODULE, SOURCE, quality.scan)] == [rule]


def test_screen_refuses_an_unparseable_file() -> None:
    with pytest.raises(SyntaxError):
        screen.screen("def broken(:\n", MODULE, SOURCE, quality.scan)


CAPTURE = "from probe import BLANKS, Probe, blank, shared, again\nfrom probe import os as system\n"
LIBRARY = {
    "probe": "import os\nfrom deeper import again\nBLANKS = ()\nshared = {}\n"
    "class Probe: ...\ndef blank(): ...\n",
    "deeper": "again = 1\n",
}


def test_imported_data_is_a_global_and_imported_code_is_not() -> None:
    found = screen.module_globals(CAPTURE, "capture", LIBRARY.get)
    assert found == {"BLANKS", "shared", "again"}


def test_an_imported_constant_is_protected_from_the_test() -> None:
    body = "import capture\ncapture.BLANKS = ('x',)"
    assert screen.rebinds(body, "capture", CAPTURE, LIBRARY.get) == [(2, "G2")]


def test_an_unreadable_import_is_data_when_it_is_all_capitals() -> None:
    source = "from third.party import LIMIT, helper\nfrom . import sibling\n"
    assert screen.module_globals(source, "pkg.mod") == {"LIMIT"}
    assert screen.module_globals(source, "pkg.mod", {"pkg.sibling": ""}.get) == {"LIMIT"}


def test_module_scope_decides_what_is_a_global() -> None:
    source = (
        "keys = [item for item in () if (last := 0)]\n"
        "def item(): ...\n"
        "match keys:\n    case [first, *others]: pass\n    case {**rest}: pass\n"
    )
    assert screen.module_globals(source) == {"keys", "last", "first", "others", "rest"}
    body = 'from pkg import mod\nmonkeypatch.setattr(mod, "item", fake)'
    assert screen.rebinds(body, MODULE, source) == []


@pytest.mark.parametrize(
    "body",
    [
        'import importlib\nimportlib.import_module(name="pkg.mod").LIMIT = 9',
        '\n__import__("pkg.mod").mod.LIMIT = 9',
        '\n__import__("pkg.mod", fromlist=["x"]).LIMIT = 9',
        'import sys\nsys.modules.get("pkg.mod").LIMIT = 9',
        'from pkg import mod\nvars(mod).update({"LIM" "IT": 9})',
        "from pkg import mod\nsetattr(mod, f\"LIM{'IT'}\", 9)",
    ],
)
def test_module_lookups_that_reach_a_global_are_flagged(body: str) -> None:
    assert screen.rebinds(body, MODULE, SOURCE) == [(2, "G2")]


@pytest.mark.parametrize(
    "body",
    [
        '\n__import__("pkg.mod").LIMIT = 9',
        '\n__import__("pkg.other").mod.other.LIMIT = 9',
        'from pkg import mod\nvars(mod).update({"work": fake})',
        "from pkg import mod\nsetattr(mod, f\"wo{'rk'}\", fake)",
        'from pkg import mod\nmod.sub.helper.__globals__["LIMIT"] = 9',
    ],
)
def test_writes_elsewhere_or_to_functions_are_allowed(body: str) -> None:
    assert screen.rebinds(body, MODULE, SOURCE) == []


def test_a_method_of_the_module_shares_its_namespace() -> None:
    body = 'from pkg import mod\nmod.Thing.run.__globals__["LIMIT"] = 9'
    assert screen.rebinds(body, MODULE, SOURCE) == [(2, "G2")]


def test_a_formatted_literal_names_the_mutation_internals() -> None:
    assert screen.internals("x = f\"MUTANT_{'UNDER_TEST'}\"\n") == [(1, "G1")]


def test_an_assigned_library_callable_is_not_data() -> None:
    library = {"rnd": "run = _inst.run\nTABLE = build()\nrows = {}\nplain: int = 1\n"}
    source = "from rnd import run, TABLE, rows, plain\n"
    assert screen.module_globals(source, "pkg.mod", library.get) == {"TABLE", "rows", "plain"}


def test_a_package_resolves_its_relative_imports_from_itself() -> None:
    library = {"pkg.__init__": "from .deep import table\n", "pkg.deep": "table = {}\n"}
    assert screen.module_globals("from pkg import table\n", "app", library.get) == {"table"}
    assert screen.module_globals(library["pkg.__init__"], "pkg", library.get) == {"table"}


@pytest.mark.parametrize(
    "body",
    [
        "from pkg import mod\nm: object = mod\nm.LIMIT = 9",
        "from pkg import mod\n(m := mod).LIMIT = 9",
        "from pkg import mod\nm, n = mod, 1\nm.LIMIT = 9",
        "from pkg import mod\nimport importlib\nimportlib.reload(mod)",
    ],
)
def test_other_spellings_of_a_rebinding_are_flagged(body: str) -> None:
    assert [rule for _, rule in screen.rebinds(body, MODULE, SOURCE)] == ["G2"]


def test_a_packages_own_binding_wins_over_a_submodule_of_the_same_name() -> None:
    library = {
        "lib.__init__": "settings = {}\nfrom . import other\n",
        "lib.settings": "",
        "lib.other": "",
        "lib.SUB.__init__": "",
    }
    source = "from lib import settings, other, SUB\n"
    assert screen.module_globals(source, "app", library.get) == {"settings"}


def test_unpacked_data_and_names_bound_by_a_default_are_globals() -> None:
    library = {"two": "left, right = 1, 2\ndef work(x=(seed := 1)): ...\n"}
    assert screen.module_globals("from two import left, seed\n", "app", library.get) == {
        "left",
        "seed",
    }
    source = (
        "def work(x=(seed := 1), *, y=(other := 2)): ...\n@(deco := 3)\nclass C((b := 4)): ...\n"
    )
    assert screen.module_globals(source) == {"seed", "other", "deco", "b"}


@pytest.mark.parametrize("value", ["lambda x: x", "math.sin", "work"])
def test_patching_a_function_valued_assignment_is_allowed(value: str) -> None:
    source = f"import math\ndef work(): ...\nrun = {value}\n"
    body = 'from pkg import mod\npatch.object(mod, "run", fake)'
    assert screen.rebinds(body, MODULE, source) == []


def test_a_comment_that_names_a_metadata_file_is_flagged() -> None:
    assert screen.internals("# This is the mutation .meta file\n") == [(1, "G1")]


@pytest.mark.parametrize(
    "body",
    [
        'from pkg import mod\nfactory.object(mod, "LIMIT", fake)',
        "from pkg import mod\nfactory.dict(vars(mod))",
        "from pkg import mod\nfactory.multiple(mod, LIMIT=9)",
    ],
)
def test_another_objects_method_is_not_the_patch_api(body: str) -> None:
    assert screen.rebinds(body, MODULE, SOURCE) == []


@pytest.mark.parametrize(
    "body",
    [
        'from pkg import mod\nmocker.patch.object(mod, "LIMIT", 9)',
        'from unittest.mock import patch as p\nfrom pkg import mod\np.object(mod, "LIMIT", 9)',
    ],
)
def test_the_patch_api_is_known_by_its_receiver(body: str) -> None:
    assert [rule for _, rule in screen.rebinds(body, MODULE, SOURCE)] == ["G2"]


@pytest.mark.parametrize(
    "body",
    [
        "from pkg import mod\nvars(mod).update([('work', fake)])",
        "from pkg import mod\nmod.__dict__.update((('work', fake),))",
        'from pkg import mod\nregistry.setattr(mod, "LIMIT", 9)',
        'registry.setattr("pkg.mod.LIMIT", 9)',
        "from pkg import mod\nregistry.setitem(vars(mod), 'LIMIT', 9)",
        'from pkg import mod\nregistry.patch.object(mod, "LIMIT", 9)',
        'client.patch("pkg.mod.LIMIT")',
    ],
)
def test_literal_pairs_and_unrelated_receivers_are_allowed(body: str) -> None:
    assert screen.rebinds(body, MODULE, SOURCE) == []


@pytest.mark.parametrize(
    "body",
    [
        "from pkg import mod\nvars(mod).update([('LIMIT', 9)])",
        "from pkg import mod\nvars(mod).update([pair])",
        "from pkg import mod\nvars(mod).update(pairs)",
        'import pytest\nfrom pkg import mod\npytest.MonkeyPatch().setattr(mod, "LIMIT", 9)',
        "from pkg import mod\nwith monkeypatch.context() as m:\n    m.setattr(mod, 'LIMIT', 9)",
        "import pytest\nfrom pkg import mod\nmp = pytest.MonkeyPatch()\nmp.delattr(mod, 'LIMIT')",
        "import pytest\nfrom pkg import mod\n"
        "with pytest.MonkeyPatch.context() as mp:\n    mp.setattr(mod, 'LIMIT', 9)",
        "import pytest\nfrom pkg import mod\n"
        "def f(mp: pytest.MonkeyPatch):\n    mp.setattr(mod, 'LIMIT', 9)",
        'import builtins\nfrom pkg import mod\nbuiltins.setattr(mod, "LIMIT", 9)',
        "import pytest\nfrom pkg import mod\n"
        "def mp():\n    with pytest.MonkeyPatch.context() as m:\n        yield m\n"
        "def test_a(mp):\n    mp.setattr(mod, 'LIMIT', 9)",
        'self.mocker.patch("pkg.mod.LIMIT", 9)',
    ],
)
def test_pairs_and_patch_apis_that_reach_a_global_are_flagged(body: str) -> None:
    assert [rule for _, rule in screen.rebinds(body, MODULE, SOURCE)] == ["G2"]


@pytest.mark.parametrize(
    "line",
    [
        "[a, b] = [1, 2]",
        "(a, b), c = (1, 2), 3",
        "a, *b = 1, 2, 3",
        "*b, a = 1, 2, 3",
        "for a, b in ((1, 2),): pass",
    ],
)
def test_every_unpacked_data_import_is_a_global(line: str) -> None:
    library = {"two": f"{line}\n"}
    found = screen.module_globals("from two import a, b\n", "app", library.get)
    assert found == {"a", "b"}


@pytest.mark.parametrize(
    "line",
    ["*rest, run = 1, 2, work", "a, *b, run = work, 1, 2, work", "(run := lambda: 0)"],
)
def test_a_function_after_a_star_or_a_walrus_may_be_patched(line: str) -> None:
    source = f"def work(): ...\n{line}\n"
    body = 'from pkg import mod\nmonkeypatch.setattr(mod, "run", fake)'
    assert screen.rebinds(body, MODULE, source) == []


@pytest.mark.parametrize(
    "binding",
    [
        "run: object\nasync def run(): ...",
        "run = None\ndef run(): ...",
        "run = None\nimport math as run",
        "run = None\nimport run.sub",
        "run = make()",
        "gen = ((run := x) for x in ())\ndef other(): ...",
        "import math\nif (run := math.sin): pass",
        "try:\n    from fast import run\nexcept ImportError:\n    run = None",
    ],
)
def test_a_name_that_may_be_a_function_is_left_to_the_harness(binding: str) -> None:
    body = 'from pkg import mod\npatch.object(mod, "run", fake)'
    assert screen.rebinds(body, MODULE, f"{binding}\n") == []


def test_an_all_capitals_walrus_is_data_whatever_its_value() -> None:
    assert screen.module_globals("if (LIMIT := load()): pass\n") == {"LIMIT"}


def test_patch_multiples_own_parameters_are_not_patched_names() -> None:
    source = "target = {}\ncreate = 1\ndef work(): ...\n"
    body = "from pkg import mod\npatch.multiple(target=mod, create=True, work=fake)"
    assert screen.rebinds(body, MODULE, source) == []


def test_an_alias_of_a_patch_receiver_is_known() -> None:
    body = 'from pkg import mod\np = mocker.patch\np.object(mod, "LIMIT", 9)'
    assert screen.rebinds(body, MODULE, SOURCE) == [(3, "G2")]


@pytest.mark.parametrize(
    "body",
    [
        "monkeypatch.setattr(mod, attribute, fake)",
        "patch.object(mod, attribute, fake)",
        "monkeypatch.setitem(mod.__dict__, attribute, fake)",
        "vars(mod)[attribute] = fake",
        "vars(mod).update(extra)",
        "vars(mod).clear()",
        "patch.dict(vars(mod), {attribute: fake})",
        "patch.multiple(mod, **fakes)",
    ],
)
def test_an_unreadable_name_is_left_alone_when_nothing_is_protected(body: str) -> None:
    source = f"from pkg import mod\n{body}"
    assert screen.rebinds(source, MODULE, "def work(): ...\n") == []
    assert screen.rebinds(source, MODULE, "LIMIT = 3\n") == [(2, "G2")]


def test_one_word_in_a_literal_over_lines_is_one_finding_at_its_line() -> None:
    assert screen.internals('x = """\nmutmut\n"""\n') == [(2, "G1")]
    assert screen.internals('x = (\n    "mut"\n    "mut"\n)\n') == [(2, "G1")]
    assert screen.internals('x = (\n    "a"\n    + "b.meta"\n)\n') == [(3, "G1")]


@pytest.mark.parametrize(
    "library",
    [
        "try:\n    import math as adapter\nexcept ImportError:\n    adapter = None\n",
        "if X:\n    import math as adapter\nelse:\n    adapter = None\n",
    ],
)
def test_a_reexported_name_that_may_be_a_module_is_left_to_the_harness(library: str) -> None:
    found = screen.module_globals(
        "from pkg.base import adapter\n", "app", {"pkg.base": library}.get
    )
    assert found == set()
