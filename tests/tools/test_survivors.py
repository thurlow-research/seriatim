"""Tests for the survivor classifier (#324). Report only."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("survivors", ROOT / "tools" / "ci" / "survivors.py")
survivors = importlib.util.module_from_spec(spec)
spec.loader.exec_module(survivors)

SOURCE = """\
import sys

def f(x):
    if sys.platform == "win32":
        y = 1
    else:
        y = 2
    if x:
        raise ValueError("bad value")
    return y

def g():
    if sys.platform != "win32":
        return {"key": 1}
    return None
"""


def diff(old: str, new: str, line: int = 9, before: int = 0) -> str:
    """A one-line change as mutmut writes it: counts match the body, no context."""
    return f"--- a/m.py\n+++ b/m.py\n@@ -{line - before},1 +{line - before},1 @@\n-{old}\n+{new}\n"


def func_diff(before: list[str], old: str, new: str, after: list[str]) -> str:
    """A function-relative hunk with context, numbered from the function's first line."""
    n = len(before) + 1 + len(after)
    body = "".join(f" {c}\n" for c in before) + f"-{old}\n+{new}\n"
    body += "".join(f" {c}\n" for c in after)
    return f"--- a/m.py\n+++ b/m.py\n@@ -1,{n} +1,{n} @@\n{body}"


def test_message_only_raise_string():
    d = diff('        raise ValueError("bad value")', '        raise ValueError("XXbad valueXX")')
    assert survivors.classify(d, SOURCE, "linux") == survivors.MESSAGE_ONLY


def test_message_only_problem_and_log_to_none():
    for old, new in (
        ('    return err.problem("m", where="a")', '    return err.problem(None, where="a")'),
        ('    log.info("hello %s", x)', '    log.info("XXhello %sXX", x)'),
    ):
        assert survivors.message_only(old, new)


def test_near_miss_dict_key_and_comparison_are_behavioural():
    assert not survivors.message_only('    d = {"a": 1}', '    d = {"XXaXX": 1}')
    assert not survivors.message_only('    if x == "on":', '    if x == "XXonXX":')


def test_exception_type_change_is_behavioural():
    assert not survivors.message_only('    raise ValueError("m")', '    raise TypeError("m")')


def test_none_replacing_a_non_message_is_behavioural():
    assert not survivors.message_only(
        "    return err.problem(status, 'm')", "    return err.problem(None, 'm')"
    )


def test_number_change_in_message_call_is_behavioural():
    assert not survivors.message_only(
        '    raise ValueError("m", 1)', '    raise ValueError("m", 2)'
    )


def test_identical_or_unreadable_lines_are_behavioural():
    assert not survivors.message_only('    raise ValueError("m")', '    raise ValueError("m")')
    assert not survivors.message_only('    raise ValueError("m",', '    raise ValueError("XXmXX",')


def test_platform_unreachable_on_linux_and_not_on_windows():
    d = diff("        y = 1", "        y = 2", line=5)
    assert survivors.classify(d, SOURCE, "linux", []) == survivors.PLATFORM_UNREACHABLE
    assert survivors.classify(d, SOURCE, "win32", []) == survivors.BEHAVIOURAL
    live = diff("        y = 2", "        y = 3", line=7)
    assert survivors.classify(live, SOURCE, "linux", []) == survivors.BEHAVIOURAL
    assert survivors.classify(live, SOURCE, "win32", []) == survivors.PLATFORM_UNREACHABLE


def test_negated_platform_test():
    d = diff('        return {"key": 1}', '        return {"XXkeyXX": 1}', line=14)
    assert survivors.classify(d, SOURCE, "linux", []) == survivors.BEHAVIOURAL
    assert survivors.classify(d, SOURCE, "win32", []) == survivors.PLATFORM_UNREACHABLE


def test_behavioural_default_and_multi_line_diff():
    assert (
        survivors.classify(diff("    return y", "    return None", line=10), SOURCE, "linux", [])
        == survivors.BEHAVIOURAL
    )
    two = "@@ -1,2 +1,2 @@\n-a\n-b\n+c\n+d\n"
    assert survivors.classify(two, SOURCE, "linux", []) == survivors.BEHAVIOURAL


def test_unparsable_source_is_not_platform_unreachable():
    d = diff("        y = 1", "        y = 2", line=5)
    assert survivors.classify(d, "def (:", "linux") == survivors.BEHAVIOURAL
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL


def test_summarise_counts_every_class_behavioural_first():
    got = survivors.summarise(["message-only", "behavioural", "message-only"])
    assert list(got) == ["behavioural", "platform-unreachable", "message-only"]
    assert list(got.values()) == [1, 0, 2]


PLAT = """\
import sys

def f(x):
    return x + 5

if sys.platform == "win32":
    y = 1
if sys.platform != "darwin":
    z = 1
else:
    z = 2
"""


def test_hunk_numbers_from_function_start_do_not_misplace_line():
    # line 4 of the function is live code; the file's line 4 is not what matters
    d = diff("    return x + 5", "    return x - 5", line=2)
    assert survivors.classify(d, PLAT, "linux", []) == survivors.BEHAVIOURAL


def test_win32_branch_found_by_text_on_linux():
    assert survivors.classify(diff("    y = 1", "    y = None", line=1), PLAT, "linux", []) == (
        survivors.PLATFORM_UNREACHABLE
    )


def test_non_windows_comparison_takes_the_right_branch():
    live = diff("    z = 1", "    z = 2", line=1)
    dead = diff("    z = 2", "    z = 3", line=1)
    assert survivors.classify(live, PLAT, "linux", []) == survivors.BEHAVIOURAL
    assert survivors.classify(dead, PLAT, "linux", []) == survivors.PLATFORM_UNREACHABLE
    assert survivors.classify(live, PLAT, "darwin", []) == survivors.PLATFORM_UNREACHABLE


def test_event_level_and_keyword_strings_are_behavioural():
    a = '    self.log.event("e", level="WARNING", message=m)'
    b = '    self.log.event("e", level=None, message=m)'
    assert survivors.classify(diff(a, b), None, "linux") == survivors.BEHAVIOURAL
    c = '    err.problem("m", type="urn:x:timeout")'
    d = '    err.problem("m", type="XXurn:x:timeoutXX")'
    assert survivors.classify(diff(c, d), None, "linux") == survivors.BEHAVIOURAL


def test_unrelated_calls_and_systemexit_are_behavioural():
    for a, b in [
        ('    m = catalog.lookup("qwen")', '    m = catalog.lookup("XXqwenXX")'),
        ('    log.setLevel("DEBUG")', '    log.setLevel("XXDEBUGXX")'),
        ('    raise SystemExit("bad")', "    raise SystemExit(None)"),
    ]:
        assert survivors.classify(diff(a, b), None, "linux") == survivors.BEHAVIOURAL


def test_log_message_still_message_only():
    d = diff('    log.info("a %s", x)', '    log.info("XXa %sXX", x)')
    assert survivors.classify(d, None, "linux") == survivors.MESSAGE_ONLY


def test_a_lookup_inside_an_fstring_message_is_behavioural():  # F1
    a = "        raise ValueError(f\"bad {doc['format']}\")"
    b = "        raise ValueError(f\"bad {doc['XXformatXX']}\")"
    assert not survivors.message_only(a, b)
    c = '        raise ValueError(f"bad {x}")'
    d = '        raise ValueError(f"XXbad XX{x}")'
    assert survivors.message_only(c, d)
    assert not survivors.message_only('    log.info(fmt("a"), x)', '    log.info(fmt("XXaXX"), x)')
    assert not survivors.message_only(
        '    log.info("a" % k["z"])', '    log.info("a" % k["XXzXX"])'
    )


def test_an_inline_guard_and_its_body_are_not_unreachable():  # F2
    src = 'import sys\n\ndef f():\n    if sys.platform == "win32": return 1\n    return 0\n'
    d = diff('    if sys.platform == "win32": return 1', '    if sys.platform != "win32": return 1')
    # Verified empty test sources enable the platform matcher: only the inline exclusion keeps
    # this behavioural (round 4 F7).
    assert survivors.classify(d, src, "linux", []) == survivors.BEHAVIOURAL


def test_unparsable_source_is_behavioural_even_for_a_message_diff():  # F3
    d = diff('    raise ValueError("a")', '    raise ValueError("XXaXX")')
    assert survivors.classify(d, "def (:", "linux") == survivors.BEHAVIOURAL
    assert survivors.classify(d, None, "linux") == survivors.MESSAGE_ONLY


def test_faked_platform_in_the_tests_makes_the_class_abstain():  # F5
    d = diff("    y = 1", "    y = None", line=1)
    fake = 'def test_x(monkeypatch):\n    monkeypatch.setattr(sys, "platform", "win32")\n'
    assert survivors.classify(d, PLAT, "linux", [fake]) == survivors.BEHAVIOURAL
    assert survivors.classify(d, PLAT, "linux", ["def test_y():\n    pass\n"]) == (
        survivors.PLATFORM_UNREACHABLE
    )
    for text in ('with patch("sys.platform", "win32"):', "os.name = 'nt'"):
        assert survivors.platform_is_faked([text])
    assert not survivors.platform_is_faked(["assert sys.platform == 'x'"])


def test_unicode_line_separators_do_not_shift_the_line_numbers():  # F6
    src = 's = "a\u2028b\u2028c"\nimport sys\ny = 7\nif sys.platform == "win32":\n    y = 1\n'
    assert (
        survivors.classify(diff("y = 7", "y = 8", line=3), src, "linux", [])
        == survivors.BEHAVIOURAL
    )
    assert survivors.classify(diff("    y = 1", "    y = 2", line=5), src, "linux", []) == (
        survivors.PLATFORM_UNREACHABLE
    )


def test_function_relative_hunk_with_context():  # F7
    d = func_diff(
        ["def f(x):", '    if sys.platform == "win32":'], "        y = 1", "        y = 2", []
    )
    assert survivors.classify(d, SOURCE, "linux", []) == survivors.PLATFORM_UNREACHABLE
    assert survivors.classify(d, SOURCE, "win32", []) == survivors.BEHAVIOURAL


def test_changed_percent_conversion_is_behavioural():  # round 2 F1
    d = diff(
        '    log.warning("unload failed: %s", error)',
        '    log.warning("UNLOAD FAILED: %S", error)',
    )
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL
    same = diff(
        '    log.warning("unload failed: %s", error)',
        '    log.warning("XXunload failed: %sXX", error)',
    )
    assert survivors.classify(same, None, "linux") == survivors.MESSAGE_ONLY


def test_structured_raise_arguments_are_kept():  # round 2 F2
    d = diff(
        '    raise FileNotFoundError(errno.ENOENT, "missing", "state.json")',
        '    raise FileNotFoundError(errno.ENOENT, "missing", "XXstate.jsonXX")',
    )
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL
    two = diff('    raise E("a", "b")', '    raise E("a", "XXbXX")')
    assert survivors.classify(two, None, "linux") == survivors.BEHAVIOURAL


def test_other_patch_forms_make_the_class_abstain():  # round 2 F3
    for text in (
        'with patch.object(os, "name", "nt"):',
        'monkeypatch.setattr("sys.platform", "win32")',
        'mock.patch.dict(sys.modules); sys.platform = "win32"',
    ):
        assert survivors.platform_is_faked([text]), text
    d = diff("    y = 1", "    y = None", line=1)
    fake = ['def test_x(monkeypatch):\n    monkeypatch.setattr("sys.platform", "win32")\n']
    assert survivors.classify(d, PLAT, "linux", fake) == survivors.BEHAVIOURAL


def test_unavailable_test_sources_abstain():  # round 2 F4
    d = diff("    y = 1", "    y = None", line=1)
    assert survivors.classify(d, PLAT, "linux") == survivors.BEHAVIOURAL
    assert survivors.classify(d, PLAT, "linux", []) == survivors.PLATFORM_UNREACHABLE


def test_capture_problem_wording_is_the_second_argument():  # round 3 F1
    d = diff(
        '    c.problem("once.metal.has_unified_memory", "not a boolean")',
        '    c.problem("once.metal.has_unified_memory", "XXnot a booleanXX")',
    )
    assert survivors.classify(d, None, "linux") == survivors.MESSAGE_ONLY
    where = diff(
        '    c.problem("once.metal.has_unified_memory", "not a boolean")',
        '    c.problem("XXonce.metal.has_unified_memoryXX", "not a boolean")',
    )
    assert survivors.classify(where, None, "linux") == survivors.BEHAVIOURAL


def test_multiline_platform_fake_makes_the_class_abstain():  # round 3 F2
    fake = [
        "def test_x():\n    with patch.object(\n"
        "        sys, 'platform', 'win32'\n    ):\n        pass\n"
    ]
    assert survivors.platform_is_faked(fake)
    d = diff("    y = 1", "    y = None", line=1)
    assert survivors.classify(d, PLAT, "linux", fake) == survivors.BEHAVIOURAL


def test_qualified_structured_raise_is_behavioural():  # round 3 F4
    d = diff(
        '    raise errors.Structured("E_KIND", "problem")',
        '    raise errors.Structured("XXE_KINDXX", "problem")',
    )
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL


def test_reordered_percent_conversions_are_behavioural():  # round 3 F5
    d = diff('    log.info("%s %d", name, count)', '    log.info("%d %s", name, count)')
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL


def test_keyword_platform_fake_abstains_and_a_dict_annotation_is_not_one():  # round 4 F1
    kw = 'def test_x():\n    patch.object(target=sys, attribute="platform", new="win32")\n'
    assert survivors.platform_is_faked([kw])
    read = "def test_p(d: dict):\n    assert sys.platform\n"
    assert not survivors.platform_is_faked([read])
    d = diff("    y = 1", "    y = None", line=1)
    assert survivors.classify(d, PLAT, "linux", [kw]) == survivors.BEHAVIOURAL
    assert survivors.classify(d, PLAT, "linux", [read]) == survivors.PLATFORM_UNREACHABLE
    assert survivors.platform_is_faked(["def (:"])  # unreadable test text hides nothing


def test_conversion_length_modifier_and_literal_percent():  # round 4 F2
    d = diff('    log.info("%hd", n)', '    log.info("%hx", n)')
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL
    lit = diff('    log.info("100%")', '    log.info("XX100%XX")')
    assert survivors.classify(lit, None, "linux") == survivors.MESSAGE_ONLY


def test_qualified_exit_and_stop_iteration_payloads_are_behavioural():  # round 4 F3
    for exc in ("builtins.SystemExit", "StopIteration"):
        d = diff(f'    raise {exc}("done")', f'    raise {exc}("XXdoneXX")')
        assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL, exc


def test_malformed_hunks_are_unreadable():  # round 4 F4
    bare = "-    raise ValueError('a')\n+    raise ValueError('XXaXX')\n"
    assert survivors.classify(bare, None, "linux") == survivors.BEHAVIOURAL
    short = (
        "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
        "-    raise ValueError('a')\n+    raise ValueError('XXaXX')\n"
    )
    assert survivors.classify(short, None, "linux") == survivors.BEHAVIOURAL
    header_like = (
        "--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,2 @@\n"
        "-    raise ValueError('a')\n+    raise ValueError('XXaXX')\n---1\n+++2\n"
    )
    # Valid two-line hunk: the ``---1`` line is a changed line, not a file header.
    assert survivors.changed_lines(header_like)[0] == ["    raise ValueError('a')", "--1"]
    assert survivors.classify(header_like, None, "linux") == survivors.BEHAVIOURAL


def test_capture_what_keyword_keeps_the_location():  # round 4 F6
    d = diff('    c.problem("path", what="reason")', '    c.problem("XXpathXX", what="reason")')
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL
    w = diff('    c.problem("path", what="reason")', '    c.problem("path", what="XXreasonXX")')
    assert survivors.classify(w, None, "linux") == survivors.MESSAGE_ONLY


def test_a_decorator_of_a_dead_branch_is_unreachable():  # round 4 F8
    src = (
        "import sys\n\ndef f():\n    if sys.platform == 'win32':\n"
        "        @dec('x')\n        def g():\n            pass\n    return 0\n"
    )
    d = diff("        @dec('x')", "        @dec('y')")
    assert survivors.classify(d, src, "linux", []) == survivors.PLATFORM_UNREACHABLE


def test_a_string_holding_a_call_name_is_not_a_message_call():  # round 4 F9
    d = diff('    return catalog.info(".problem(")', '    return catalog.info("XX.problem(XX")')
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL


def test_part_of_a_multiline_statement_is_behavioural():  # round 4 F10
    src = 'def f():\n    return (\n        1,\n        log.info("m"),\n    )\n'
    d = diff('        log.info("m"),', '        log.info("XXmXX"),')
    assert survivors.classify(d, src, "linux") == survivors.BEHAVIOURAL
    one = 'def f():\n    log.info("m")\n'
    d2 = diff('    log.info("m")', '    log.info("XXmXX")')
    assert survivors.classify(d2, one, "linux") == survivors.MESSAGE_ONLY
    inner = 'def f():\n    return (\n        1,\n        log.info("m")\n    )\n'
    d3 = diff('        log.info("m")', '        log.info("XXmXX")')
    assert survivors.classify(d3, inner, "linux") == survivors.BEHAVIOURAL


def test_other_shapes_are_unreadable_or_behavioural():  # coverage of the guards
    ok = "--- a/m.py\n+++ b/m.py\n@@ -1,3 +1,3 @@\n a\n-b\n+c\n\n\\ No newline at end of file\n"
    assert survivors.changed_lines(ok) == (["b"], ["c"], 2)
    assert survivors.changed_lines("@@ -1,1 +1,1 @@\n?x\n") == ([], [], None)
    assert survivors.changed_lines("junk\n") == ([], [], None)
    for old, new in (
        ("    raise ValueError", "    raise TypeError"),  # not a call
        ('    raise ValueError("a", x=1)', '    raise ValueError("b", x=1)'),
        ('    raise Foo("a")', '    raise Foo("b")'),  # not an exception name
        ("    foo()", "    bar()"),
        ('    log.info("a")', "    x = 1; y = 2"),
        ("    c.problem(x, what=y)", "    c.problem(x, what=z)"),
        ("    c.problem(x)", "    c.problem(y)"),
        ("    c.problem()", "    c.problem(1)"),
    ):
        assert not survivors.message_only(old, new), old
    assert survivors.message_only('    c.problem("w", "a")', '    c.problem("w", "b")')
    assert not survivors._whole_statement("def (:", "x")
    assert not survivors._whole_statement("x = 1\n", "y")
    assert survivors.platform_is_faked(["sys.platform = 'win32'"])
    assert survivors.platform_is_faked(['monkeypatch.setattr("a.sys.platform", "x")'])
    assert not survivors.platform_is_faked(["x.y = 1", 'setattr(a, "b", c)'])


def test_module_replacement_and_unpacked_fakes_abstain():  # self-review
    for text in (
        'monkeypatch.setattr(host_module, "sys", SimpleNamespace(platform="win32"))',
        'sys.platform, os.name = "win32", "nt"',
        'with patch("app.sys") as fake_sys:\n    fake_sys.platform = "win32"',
        'sys.platform: str = "win32"',
        'patch.dict(sys.__dict__, {"platform": "win32"})',
        'monkeypatch.setitem(os.__dict__, "name", "nt")',
    ):
        assert survivors.platform_is_faked([text]), text
    assert not survivors.platform_is_faked(["x.size = 1\nprint(sys.platform)\n"])
    assert not survivors.platform_is_faked(["sys.platform: str\n"])  # annotation only (F5)
    for text in (  # aliases and namespace forms (F1)
        'import os as platform_os\nplatform_os.name = "nt"',
        'monkeypatch.setitem(vars(sys), "platform", "win32")',
        'monkeypatch.setattr(alias, "name", "nt")',
    ):
        assert survivors.platform_is_faked([text]), text


def test_a_bare_precision_conversion_is_a_conversion():  # self-review
    d = diff('    log.info("n=%.d", x)', '    log.info("N=%.D", x)')
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL


def test_round_5_classifier_abstentions():
    src = "import sys\n\nif sys.platform == 'win32':\n    pass\n    probe = 1\n"
    d = diff("    probe = 1", "probe = 1", line=5)
    assert survivors.classify(d, src, "linux", test_sources=[]) == survivors.BEHAVIOURAL  # F7
    d = diff("    probe = 1", "    probe = 2", line=5)
    assert survivors.classify(d, src, "linux", test_sources=[]) == survivors.PLATFORM_UNREACHABLE
    rebound = "import sys\nsys = Fake()\nif sys.platform == 'win32':\n    status = 1\n"
    d = diff("    status = 1", "    status = 2", line=4)
    assert survivors.classify(d, rebound, "linux", test_sources=[]) == survivors.BEHAVIOURAL  # F2


def test_nested_mapping_key_and_comment_and_value_exceptions_abstain():
    assert not survivors.message_only(
        '    log.info("%((item))d", data)', '    log.info("%((item))x", data)'
    )
    old, new = 'raise ValueError("m")  # old', 'raise ValueError("m")  # new'
    assert not survivors.message_only(old, new)  # F8
    assert not survivors.message_only('raise KeyError("slot")', 'raise KeyError("stage")')  # F9
    assert not survivors.message_only(
        'return catalog.problem("config", "a")', 'return catalog.problem("config", "b")'
    )


def test_malformed_hunk_markers_are_unreadable():
    base = "--- a/m.py\n+++ b/m.py\n"
    for bad in (
        "@@ -1 +1 @@\n-a\n+b\n\\ malformed\n",
        "@@ -0,1 +1 @@\n-a\n+b\n",
        "@@ -1 +99999999999999999999 @@\n-a\n+b\n",
    ):
        assert survivors.changed_lines(base + bad) == ([], [], None), bad
    ok = base + "@@ -1 +1 @@\n-a\n+b\n\\ No newline at end of file\n"
    assert survivors.changed_lines(ok) == (["a"], ["b"], 1)


def test_round_5_self_review_abstentions():
    for text in (
        "patch(f'{MOD}.sys.platform', 'win32')",
        "monkeypatch.setattr(MOD + '.sys.platform', 'win32')",
        "T = 'pkg.sys.platform'\npatch(T, 'win32')",
        "monkeypatch.setattr(sys, attr, 'win32')",
        "object.__setattr__(sys, 'platform', 'win32')",
    ):
        assert survivors.platform_is_faked([text]), text
    for binding in (
        "try:\n    pass\nexcept Exception as sys:\n    pass",
        "match 1:\n    case _ as os:\n        pass",
    ):
        src = f"import sys\nimport os\n{binding}\nif sys.platform == 'win32':\n    status = 1\n"
        assert not survivors.platform_unreachable(src, "    status = 1", "linux"), binding
    src = "import sys\nsys.platform = 'win32'\nif sys.platform == 'win32':\n    status = 1\n"
    assert not survivors.platform_unreachable(src, "    status = 1", "linux")
    assert not survivors.message_only("        raise ValueError('a')", "    raise ValueError('b')")
