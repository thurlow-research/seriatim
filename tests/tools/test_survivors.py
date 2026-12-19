"""Tests for the survivor classifier (#324; SPEC REQ-61). Report only."""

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
    return f"--- a/m.py\n+++ b/m.py\n@@ -{line - before},4 +{line - before},4 @@\n-{old}\n+{new}\n"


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
    assert survivors.classify(d, SOURCE, "linux") == survivors.PLATFORM_UNREACHABLE
    assert survivors.classify(d, SOURCE, "win32") == survivors.BEHAVIOURAL
    live = diff("        y = 2", "        y = 3", line=7)
    assert survivors.classify(live, SOURCE, "linux") == survivors.BEHAVIOURAL
    assert survivors.classify(live, SOURCE, "win32") == survivors.PLATFORM_UNREACHABLE


def test_negated_platform_test():
    d = diff('        return {"key": 1}', '        return {"XXkeyXX": 1}', line=14)
    assert survivors.classify(d, SOURCE, "linux") == survivors.BEHAVIOURAL
    assert survivors.classify(d, SOURCE, "win32") == survivors.PLATFORM_UNREACHABLE


def test_behavioural_default_and_multi_line_diff():
    assert (
        survivors.classify(diff("    return y", "    return None", line=10), SOURCE, "linux")
        == survivors.BEHAVIOURAL
    )
    two = "@@ -1,2 +1,2 @@\n-a\n-b\n+c\n+d\n"
    assert survivors.classify(two, SOURCE, "linux") == survivors.BEHAVIOURAL


def test_unparsable_source_is_not_platform_unreachable():
    d = diff("        y = 1", "        y = 2", line=5)
    assert survivors.classify(d, "def (:", "linux") == survivors.BEHAVIOURAL
    assert survivors.classify(d, None, "linux") == survivors.BEHAVIOURAL


def test_summarise_counts_every_class_behavioural_first():
    got = survivors.summarise(["message-only", "behavioural", "message-only"])
    assert list(got) == ["behavioural", "platform-unreachable", "message-only"]
    assert list(got.values()) == [1, 0, 2]
