"""Tests for the CI scripts under tools/ci/ (SPEC REQ-51, REQ-61, REQ-63)."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mutation = load("mutation")
ip_literals = load("ip_literals")
pr_size = load("pr_size")
contract_lint = load("contract_lint")
private_terms = load("private_terms")

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
posix_only = pytest.mark.skipif(os.name != "posix", reason="CI runs this on ubuntu only")


def stats(**kw):
    base = dict.fromkeys(mutation.EXPECTED_KEYS, 0)
    base.update(kw)
    return base


# --- mutation score (REQ-61) ------------------------------------------------------------


def test_score_counts_timeouts_as_killed():
    assert mutation.score(stats(killed=6, timeout=2, survived=2, total=10)) == (0.8, 10)


def test_score_excludes_skipped_and_counts_no_tests_suspicious_segfault_against():
    s = stats(killed=3, skipped=4, no_tests=1, suspicious=1, segfault=1, total=10)
    assert mutation.score(s) == (0.5, 6)


def test_score_with_nothing_scored():
    assert mutation.score(stats(skipped=2, total=2)) == (1.0, 0)


@pytest.mark.parametrize(
    "bad, why",
    [
        ([], "not a JSON object"),
        ({k: 0 for k in mutation.EXPECTED_KEYS - {"segfault"}}, "unknown export format"),
        (stats(extra=0), "unknown export format"),
        (stats(killed="1", total=1), "not a non-negative integer"),
        (stats(killed=True, total=1), "not a non-negative integer"),
        (stats(killed=-1, total=-1), "not a non-negative integer"),
        (stats(killed=1, total=1, check_was_interrupted_by_user=1), "interrupted"),
        (stats(total=16), "16 of 16 mutants were not checked"),
    ],
)
def test_score_rejects_bad_exports(bad, why):
    with pytest.raises(mutation.GateError, match=why):
        mutation.score(bad)


def test_score_file_missing_and_malformed(tmp_path):
    with pytest.raises(mutation.GateError, match="no export"):
        mutation.score_file(tmp_path / "nope.json")
    (tmp_path / "bad.json").write_text("{")
    with pytest.raises(mutation.GateError, match="malformed"):
        mutation.score_file(tmp_path / "bad.json")


def test_main_score_threshold(tmp_path, capsys):
    f = tmp_path / "s.json"
    f.write_text(json.dumps(stats(killed=3, survived=1, total=4)))
    assert mutation.main(["--score", str(f)]) == 0
    f.write_text(json.dumps(stats(killed=2, survived=2, total=4)))
    assert mutation.main(["--score", str(f)]) == 1
    assert "below 75 %" in capsys.readouterr().out
    f.write_text("{}")
    assert mutation.main(["--score", str(f)]) == 1


@pytest.mark.parametrize("outcome", ["passes", "mutmut fails", "raises"])
def test_run_package_restores_pyproject(tmp_path, monkeypatch, outcome):
    pdir = tmp_path / "node"
    pdir.mkdir()
    original = b'[tool.mutmut]\nonly_mutate = ["seriatim_node/*"]\nx = 1\n'
    (pdir / "pyproject.toml").write_bytes(original)
    seen = []

    def fake_run(cmd, cwd, check):
        seen.append((pdir / "pyproject.toml").read_text(encoding="utf-8"))
        if outcome == "raises":
            raise OSError("no uv")
        return subprocess.CompletedProcess(cmd, 1 if outcome == "mutmut fails" else 0)

    monkeypatch.setattr(mutation.subprocess, "run", fake_run)
    monkeypatch.setattr(mutation, "staged", lambda pdir: contextlib.nullcontext())
    monkeypatch.setattr(mutation, "generated_mutants", lambda pdir, files: 3)
    monkeypatch.setattr(mutation, "score_file", lambda path: (90.0, 3))
    if outcome == "passes":
        assert mutation.run_package(str(pdir), ["seriatim_node/gate.py"]) == (90.0, 3)
    else:
        with pytest.raises((mutation.GateError, OSError)):
            mutation.run_package(str(pdir), ["seriatim_node/gate.py"])
    assert 'only_mutate = ["seriatim_node/gate.py"]' in seen[0]  # edited during the run
    assert (pdir / "pyproject.toml").read_bytes() == original  # and restored after it


def test_set_only_mutate():
    text = '[tool.mutmut]\nonly_mutate = ["seriatim_node/*"]\nx = 1\n'
    out = mutation.set_only_mutate(text, ["seriatim_node/gate.py"])
    assert 'only_mutate = ["seriatim_node/gate.py"]\nx = 1' in out
    with pytest.raises(mutation.GateError):
        mutation.set_only_mutate("x = 1\n", ["a.py"])
    with pytest.raises(mutation.GateError):
        mutation.set_only_mutate(text + text, ["a.py"])


def test_set_only_mutate_keeps_crlf():
    text = '[tool.mutmut]\r\nonly_mutate = ["seriatim_node/*"]\r\nx = 1\r\n'
    out = mutation.set_only_mutate(text, ["a.py"])
    assert out == '[tool.mutmut]\r\nonly_mutate = ["a.py"]\r\nx = 1\r\n'


def test_by_package():
    files = ["node/seriatim_node/a.py", "gateway/g/b.py", "node/seriatim_node/c.py"]
    assert mutation.by_package(files) == {
        "node": ["seriatim_node/a.py", "seriatim_node/c.py"],
        "gateway": ["g/b.py"],
    }


def test_staged_copies_tests_and_contract_then_removes_them(tmp_path):
    for d in ("tests/node", "contract", "pkg"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "tests" / "node" / "test_x.py").write_text("")
    pdir = tmp_path / "pkg"
    with mutation.staged(pdir, root=tmp_path):
        assert (pdir / "tests" / "node" / "test_x.py").exists()
        assert (pdir / "contract").is_dir()
    assert not (pdir / "tests").exists() and not (pdir / "contract").exists()
    with pytest.raises(RuntimeError):
        with mutation.staged(pdir, root=tmp_path):
            raise RuntimeError
    assert not (pdir / "tests").exists()
    (pdir / "tests").mkdir()
    with pytest.raises(mutation.GateError, match="already exists"):
        with mutation.staged(pdir, root=tmp_path):
            pass


def test_staged_starts_with_no_mutants_from_an_earlier_run(tmp_path):
    (tmp_path / "tests").mkdir()
    pdir = tmp_path / "pkg"
    stale = pdir / "mutants" / "seriatim_node" / "gate.py.meta"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"exit_code_by_key": {"x": 0}}')
    with mutation.staged(pdir, root=tmp_path):
        assert not (pdir / "mutants").exists()


def test_changed_files_needs_a_sha():
    with pytest.raises(mutation.GateError, match="40-character"):
        mutation.changed_files("main")


# --- IP literals (REQ-51) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        b"127.0.0.1",
        b"127.255.0.9",
        b"0.0.0.0",
        b"192.0.2.5",
        b"198.51.100.0/24",
        b"203.0.113.77",
        b"::1",
        b"[::1]:11434",
        b"::ffff:127.0.0.1 and ::ffff:7f00:1 and ::ffff:c000:205",
        b"version 0.40.16 and 1.2.3",
        b"12:34:56 and aa:bb:cc:dd:ee:ff",
        b'echo "::error::x" and std::vector and License :: OSI',
        b"sha256:abcdef0123456789",
        b"Ruby::Cafe and Foo::Bar::baz and key:::1 and IP:" + b":".join([b"", b"", b"1"]),
        b"2026-11-16T10:00:00.123Z",
        # Slices are not addresses (#207).
        b"xs[0::2] and xs[::2] and a[:, 0::2] and a[1::3, ::2] and xs[a::b] and f(x)[::2]",
        # A nested index, a space before the bracket, a hex slice then a comma (#212).
        b"a[b[0], 0::2] and xs [0::2] and a[a::b, :] and a[f(x), 0::2] and m[0] [1::2]",
        # Two "::"s are no address, and no label is peeled off one (#212).
        b"ab::cd::ef and 12:30:45",
        # A fingerprint or hex dump: single colons only, so no labels are peeled (#212).
        b"MD5 " + b":".join([b"4a", b"51"] * 8) + b" and SHA256: " + b":".join([b"ab"] * 32),
        b"xs [1::2] and m[0] [3::]",
        # A parenthesis in a quoted string is no bracket (#213 review F4).
        *(
            b"a[" + q + b", " + b"::".join([b"0", b"2"]) + b"]"
            for q in (b'"("', b'")"', b"'('", b'"\\"("')
        ),
        # An apostrophe left open on the line: quotes are ignored (#213 review F4).
        b"don't: a[:, 0::2]",
        # A string opened before the look-back window, and a triple-quoted one (#213 F7).
        b'f("' + b"x" * 250 + b'", a["(", ' + b"::".join([b"0", b"2"]) + b"])",
        b"f('" + b"x" * 250 + b'\', a["(", ' + b"::".join([b"0", b"2"]) + b"])",
        b'a["""x"(""", ' + b"::".join([b"0", b"2"]) + b"]",
        b"a['''x'(''', " + b"::".join([b"0", b"2"]) + b"]",
        b'f("' + b"x" * 250 + b'""", a["(", ' + b"::".join([b"0", b"2"]) + b"])",
        # Nine or more hex groups with single colons, the first one a label (#213 review F3).
        b":".join([b"fe80", *b"1 2 3 4 5 6 7 8".split()]),
        b":".join([b"fe80", *b"1 2 3 4 5 6 7 8 9".split()]),
        b"IP:" + b":".join([b"fe80", *b"1 2 3 4 5 6 7 8".split()]),
        # Labels past the shared budget of 32 leave no address (#213 review F5).
        b"b:" * 33 + b":".join([*b"1 2 3 4 5 6".split(), b"", b"7"]),
        b"w:" * 32 + b"12:" * 32 + b":".join([b"fe80", b"", b"1"]),
        b"w:" * 33 + b":".join([b"fe80", b"", b"1"]),
        # A chain that a hyphen restarts keeps the budget counted from its start (#213 F8).
        b"b:" * 31 + b"1:2-x:" + b":".join([b"fe80", b"", b"1"]),
        b"b:" * 30 + b"1:2-x:y:" + b":".join([b"fe80", b"", b"1"]),
        b"b:" * 29 + b"1:2-x:3:4-y:" + b":".join([b"fe80", b"", b"1"]),
        b"_ ::1-x:" + b"w:" * 32 + b":".join([b"fe80", b"", b"1"]),
        b"_:" + b"::1-x:" + b"w:" * 31 + b":".join([b"fe80", b"", b"1"]),
        # The unspecified addresses, like 0.0.0.0.
        b"::0 and 0:: and 0:0:0:0:0:0:0:0 and [::]:80",
        b"127.000.000.001 and host.ip:" + b":".join([b"", b"", b"1"]),
        # A version after a "v" word is not an address.
        b"v1." + b"2.3.4 and V10." + b"0.0.1 and 1.2.3.4.5",
    ],
)
def test_ip_allowed_or_not_an_address(text):
    assert ip_literals.find(text) == []


@pytest.mark.parametrize("spaces, reported", [(79, False), (80, True)])
def test_ip_slice_closing_bracket_within_80(spaces, reported):
    # REQ-51: a slice's "]" must come within the 80 characters after it (#213 review F10).
    literal = "::".join(("1", "2"))
    found = ip_literals.find(("xs[" + literal + " " * spaces + "]").encode())
    assert bool(found) is reported


def v4(*octets: int) -> str:
    """Build an address at run time, so the IP-literal check doesn't flag this file."""
    return ".".join(map(str, octets))


def v6(*groups: str) -> str:
    return ":".join(groups)


@pytest.mark.parametrize(
    "text, literal",
    [
        (f"host {v4(10, 1, 2, 3)}.", v4(10, 1, 2, 3)),
        (v4(8, 8, 8, 8), v4(8, 8, 8, 8)),
        (f"see {v4(192, 168, 1, 20)}:80", v4(192, 168, 1, 20)),
        (v6("fe80", "", "1"), v6("fe80", "", "1")),
        # REQ-51 allows only the IPv4 RFC 5737 ranges, not the IPv6 documentation range.
        (f"[{v6('2001', 'db8', '', '1')}]", v6("2001", "db8", "", "1")),
        (v6(*"12345678"), v6(*"12345678")),
        # "a", "", "b" joined is a valid IPv6 literal (a, six zero groups, b): flagged too.
        (f"x {v6('a', '', 'b')}", v6("a", "", "b")),
        (v6("", "", "ffff", v4(10, 0, 0, 9)), v6("", "", "ffff", v4(10, 0, 0, 9))),
        # IPv4-mapped in hex form has no dotted quad: judged by the address it maps to.
        (v6("", "", "ffff", "a00", "1"), v6("", "", "ffff", "a00", "1")),
        (f"[{v6('', '', 'ffff', 'a00', '1')}]:443", v6("", "", "ffff", "a00", "1")),
        # Sentence punctuation after an address doesn't hide it.
        (f"host {v6('fe80', '', '1')}.", v6("fe80", "", "1")),
        (f"host {v6('fe80', '', '1')}, then", v6("fe80", "", "1")),
        (f"(host {v6('fe80', '', '1')})", v6("fe80", "", "1")),
        (f"host {v6('fe80', '', '1')}: up", v6("fe80", "", "1")),
        (f"{v6('a', '', '')}.", v6("a", "", "")),
        # A "label:" straight before an address doesn't hide it.
        (f"IP:{v6('fe80', '', '1')}", v6("fe80", "", "1")),
        (f"address:{v6('fe80', '', '1')}", v6("fe80", "", "1")),
        (f"ipv6:{v6('fe80', '', '1')}.", v6("fe80", "", "1")),
        (f"x_y-z:{v6('fe80', '', '1')}", v6("fe80", "", "1")),
        # Dotted and chained labels don't hide one either (#207).
        (f"host.ip:{v6('fe80', '', '1')}", v6("fe80", "", "1")),
        (f"ns:host:{v6('fe80', '', '1')}", v6("fe80", "", "1")),
        (f"a.b-c.d:host:{v6('fe80', '', '1')}", v6("fe80", "", "1")),
        ("g:h:i:j:k:l:m:n:o:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # Zero-padded octets, and a dot or name before a dotted quad.
        (v4("010", "001", "002", "003"), v4("010", "001", "002", "003")),
        (f".{v4(10, 1, 2, 3)}", v4(10, 1, 2, 3)),
        (f"name.{v4(10, 1, 2, 3)}", v4(10, 1, 2, 3)),
        # Brackets that aren't an index (a URL, a list) still hold addresses.
        (f"http://[{v6('1', '', '2')}]/", v6("1", "", "2")),
        (f"[{v6('1', '', '2')}]:443", v6("1", "", "2")),
        (f"x = [{v6('a', '', '2')}]", v6("a", "", "2")),
        (f"xs[{v6('a', '', '2')}:", v6("a", "", "2")),
        # A slice needs a short start (an address's first group has four digits), and a
        # comma counts only inside an open index bracket.
        (f"Use a, {v6('2600', '', '1')}, or b.", v6("2600", "", "1")),
        (f"dns: [{v6('2600', '', '1')}]", v6("2600", "", "1")),
        (f"dns: [x, {v6('2606', '', '2')}]", v6("2606", "", "2")),
        (f"name,{v6('2600', '', '1')},22", v6("2600", "", "1")),
        (f"x,{v6('2600', '', '')},y", v6("2600", "", "")),
        (f"ok,{v6('20', '', '2')},x", v6("20", "", "2")),
        (f"backend[{v6('2600', '', '1')}]:443", v6("2600", "", "1")),
        (f"[ref][{v6('fe80', '', '1')}]", v6("fe80", "", "1")),
        (f"xs[{v6('fe80', '', '1')}]", v6("fe80", "", "1")),
        (f"a[:, {v6('fe80', '', '1')}]", v6("fe80", "", "1")),
        # A comma or bracket outside an open index bracket is no slice (#212).
        (f"f(a, {v6('', '', '2')}]", v6("", "", "2")),
        (f"a[b], {v6('', '', '2')}]", v6("", "", "2")),
        (f"a[b, {v6('a', '', '2')}]", v6("a", "", "2")),
        # Hex-only labels don't hide an address either (#212). The literal reported is the
        # longest valid address at the run's end.
        ("a:" * 7 + v6("fe80", "", "1"), v6(*"aaaaa", "fe80", "", "1")),
        ("1:" * 20 + v6("fe80", "", "1"), v6(*"11111", "fe80", "", "1")),
        ("ab:cd:" * 16 + v6("fe80", "", "1."), v6(*["cd", "ab"] * 2, "cd", "fe80", "", "1")),
        ("zz:a:" * 16 + v6("fe80", "", "1"), v6("a", "fe80", "", "1")),
        # The 32 boundary: the address is found only after exactly 32 labels are peeled.
        ("a:" * 32 + v6(*"123456", "", "7"), v6(*"123456", "", "7")),
        # A hex label before an address starting "::" (#212 review).
        (v6("1", "", "", "2"), v6("", "", "2")),
        (v6("ns", "12", "", "", "2"), v6("", "", "2")),
        # Reported once, though both patterns find it (#212 review).
        (" " + v6("a", "fe80", "", "1."), v6("a", "fe80", "", "1")),
        # A space before "[" is prose as often as an index: one decimal digit only.
        (f"see [{v6('', '', '5')}]", v6("", "", "5")),
        (f"Note [{v6('', '', 'a')}, x]", v6("", "", "a")),
        (f"[ref] [{v6('100', '', '1')}]", v6("100", "", "1")),
        (f"addresses [{v6('100', '', '1')}, x]", v6("100", "", "1")),
        # A final "::" keeps its run peelable; the longest address wins (#213 review F1).
        ("12:" * 8 + v6("fe80", "", ""), v6(*["12"] * 6, "fe80", "", "")),
        ("12:" * 32 + v6("fe80", "", ""), v6(*["12"] * 6, "fe80", "", "")),
        ("ns:12:" * 4 + v6("fe80", "", "") + ".", v6("12", "fe80", "", "")),
        ("x:" * 8 + v6("fe80", "", "") + ":", v6("fe80", "", "")),
        # Numeric and word labels in any order (#213 review F2).
        ("12:ns:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("ns:12:ns:12:" + v6("fe80", "", "1"), v6("12", "fe80", "", "1")),
        ("1.2-x:ns:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # Eight groups after a hex label are an address, not a fingerprint (#213 review F3).
        (v6("fe80", *"1234567"), v6("fe80", *"1234567")),
        ("IP:" + v6("fe80", *"1234567"), v6("fe80", *"1234567")),
        # Only a whole hex label counts, not a label's hex tail (#213 self-review).
        ("source:" + v6("fe80", *"1234567"), v6("fe80", *"1234567")),
        ("eth0:" + v6("fe80", *"1234567"), v6("fe80", *"1234567")),
        ("x.cafe:" + v6("fe80", *"1234567"), v6("fe80", *"1234567")),
        # A label after a hyphen that starts a word still counts (#213 self-review).
        ("--ns:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("x-12:ns:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # The longest literal, MAX_V6 long, is reported once (#213 self-review).
        (
            v6(*["0000"] * 5, "ffff", v4(172, 100, 100, 100)),
            v6(*["0000"] * 5, "ffff", v4(172, 100, 100, 100)),
        ),
        # One budget of 32 across both stages, at the boundary (#213 review F5).
        ("b:" * 32 + v6(*"123456", "", "7"), v6(*"123456", "", "7")),
        ("w:" * 16 + "12:" * 16 + v6("fe80", "", "1"), v6(*["12"] * 5, "fe80", "", "1")),
        ("w:" * 32 + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # A real address inside a nested or quoted expression is still found (#213 review F4).
        (f'a[f("("), {v6("fe80", "", "1")}]', v6("fe80", "", "1")),
        (f'a[")", {v6("fe80", "", "1")}]', v6("fe80", "", "1")),
        # Quote handling never exempts a four-digit start (#213 review F7).
        (f'f("{"x" * 250}", a["(", {v6("fe80", "", "2")}])', v6("fe80", "", "2")),
        (f'a["""x"(""", {v6("fe80", "", "2")}]', v6("fe80", "", "2")),
        # A run a hyphen or dot ends was part of a label: the chain goes on (#213 review F6).
        ("_:1:2:3-x:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("12:a:a:1.2-x:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("_:1:2:3.x:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("see " + v6("", "", "1-x") + ":" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("see " + v6("", "", ".x") + ":" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("_:" + v6("", "", "1-x") + ":" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("a:b:c-d:e:f.g:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("1:2-x:3:4-y:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # A restarted chain at the budget of 32, counted from its start (#213 review F8).
        ("b:" * 30 + "1:2-x:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("b:" * 29 + "1:2-x:y:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("b:" * 28 + "1:2-x:3:4-y:" + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # The empty groups of a "::" in a restarted run are no labels (#213 self-review).
        ("_ ::1-x:" + "w:" * 31 + v6("fe80", "", "1"), v6("fe80", "", "1")),
        ("_:" + "::1-x:" + "w:" * 30 + v6("fe80", "", "1"), v6("fe80", "", "1")),
        # Only a "v" word marks a version.
        (f"dev{v4(10, 1, 2, 3)}", v4(10, 1, 2, 3)),
        (f"_v{v4(10, 1, 2, 3)}", v4(10, 1, 2, 3)),
    ],
)
def test_ip_disallowed(text, literal):
    assert ip_literals.find(text.encode()) == [(1, literal)]


@pytest.mark.parametrize(
    "text, expected",
    [
        # Up to 32 labels are peeled off; the 33rd leaves no address (an over-long run).
        ("b:" * 32 + v6(*"123456", "", "7"), (64, v6(*"123456", "", "7"))),
        ("b:" * 33 + v6(*"123456", "", "7"), None),
        # With no "::", nothing is peeled: a fingerprint or hex dump, not labels.
        ("b:" + v6(*"12345678"), None),
        (v6("1", "", "", "2"), (2, v6("", "", "2"))),
        (v6("fe80", "", "1") + ":.", (0, v6("fe80", "", "1"))),
        # No label before an address's own "::", and none that is empty.
        (v6("g", "", "b", "", "c"), None),
        (":" + v6("fe80", "", "1") + "g", None),
        ("a:", None),
    ],
)
def test_ip_parse_v6_peels_labels(text, expected):
    got = ip_literals.parse_v6(text)
    assert (got and got[:2]) == expected


def test_ip_parse_v6_peels_only_its_share_of_labels():
    # find() passes what V6_LABELLED_RE left of the budget (#213 review F5).
    text = "b:" * 3 + v6(*"123456", "", "7")
    assert ip_literals.parse_v6(text, 3)[:2] == (6, v6(*"123456", "", "7"))
    assert ip_literals.parse_v6(text, 2) is None


def test_ip_reports_line_numbers():
    assert ip_literals.find(f"a\nb\n{v4(10, 0, 0, 1)}\n".encode()) == [(3, v4(10, 0, 0, 1))]


@pytest.mark.parametrize(
    "text",
    [
        b"ab:" * 5000 + b"zz",
        b"a:" * 5000 + b"g",
        b"1:" * 5000 + b"g",
        # A hyphen-joined run of numbers is no run of label starts (#213 self-review).
        b"-".join([b"12"] * 30000) + b":",
        # Retrying a chain a hyphen breaks stays bounded (#213 review F6).
        b"_:" + b"1:2:3-" * 10000 + b"::1",
        (b" _:" + b"1:2-x:" * 40 + b"::1") * 500,
        (b" _:" + b"1:" * 31 + b"1-") * 10000,
        # Overlapping restarted chains visit each restart once (#213 review F9).
        b"1-2:3:4:5-x:" * 2000 + b"::1",
        b"1-2:3:4:5.x:" * 2000 + b"::1",
        # A chain starts only where a run of words, dots and hyphens does (#213 self-review).
        b"a--" * 30000 + b"b",
        b"a.-" * 30000 + b"b:",
        b"12--" * 20000 + b":",
        # Peeling labels must not re-strip a long tail of punctuation each time (#212).
        b"1:" * 32 + b"::1" + b"." * 50000,
        (b" " + b"1:" * 33 + b"::" + b"." * 500) * 1000,
    ],
)
def test_ip_long_colon_runs_take_linear_time(text):
    # A quadratic or worse match takes minutes on these; linear takes milliseconds.
    start = time.monotonic()
    ip_literals.find(text * 4)
    assert time.monotonic() - start < 2


# --- git fixtures -------------------------------------------------------------------------


def git_env() -> dict[str, str]:
    """A fixed identity and no user config, so tests behave the same on any machine."""
    return {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "author@example.invalid",
        "GIT_COMMITTER_NAME": "Test Committer",
        "GIT_COMMITTER_EMAIL": "committer@example.invalid",
    }


def run_git(repo: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, env=git_env(), check=check
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    run_git(r, "init", "-q", "-b", "main")
    (r / "README").write_text("base\n")
    run_git(r, "add", "-A")
    run_git(r, "commit", "-q", "-m", "base")
    return r


def commit(repo: Path, files: dict[str, str | None], message: str = "change") -> str:
    for name, content in files.items():
        p = repo / name
        if content is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", message)
    return run_git(repo, "rev-parse", "HEAD")


# --- IP literals over the repository (REQ-51, #207) ---------------------------------------


@needs_git
def test_ip_scans_the_whole_repo_from_a_subdirectory(repo, monkeypatch, capsys):
    commit(repo, {"top.txt": f"host {v4(10, 9, 8, 7)}\n", "sub/dir/ok.txt": "fine\n"})
    monkeypatch.chdir(repo / "sub" / "dir")
    assert ip_literals.main() == 1
    out = capsys.readouterr().out
    assert "file=top.txt,line=1::IP literal" in out and v4(10, 9, 8, 7) in out


@needs_git
def test_ip_skips_submodules_and_missing_files(repo, monkeypatch, capsys):
    head = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    commit(repo, {"gone.txt": "x\n"})
    (repo / "gone.txt").unlink()  # tracked, deleted from the working tree
    monkeypatch.chdir(repo)
    assert ip_literals.tracked_files() == ["README"]
    assert ip_literals.main() == 0
    assert "no disallowed IP literals" in capsys.readouterr().out


@needs_git
def test_ip_lists_an_unmerged_file_once(repo, monkeypatch):
    commit(repo, {"c.txt": "base\n"})
    run_git(repo, "checkout", "-q", "-b", "other")
    commit(repo, {"c.txt": "other\n"})
    run_git(repo, "checkout", "-q", "main")
    commit(repo, {"c.txt": "main\n"})
    run_git(repo, "merge", "-q", "other", check=False)  # conflicts: c.txt has stages 1-3
    monkeypatch.chdir(repo)
    assert ip_literals.tracked_files() == ["README", "c.txt"]


@needs_git
@posix_only
def test_ip_skips_symlinks_and_reads_any_file_name(repo, monkeypatch, capsys):
    (repo / "adir").mkdir()
    (repo / "adir" / "f.txt").write_text("ok\n")
    os.symlink("adir", repo / "to_dir")
    os.symlink("nowhere", repo / "dangling")
    try:
        (repo / os.fsdecode(b"bad\xff.txt")).write_text(f"{v4(10, 0, 0, 2)}\n")
    except OSError:
        pytest.skip("this file system refuses a name that isn't UTF-8")
    commit(repo, {})
    monkeypatch.chdir(repo)
    assert sorted(ip_literals.tracked_files()) == sorted(
        ["README", "adir/f.txt", os.fsdecode(b"bad\xff.txt")]
    )
    assert ip_literals.main() == 1
    assert "file=bad\\xff.txt,line=1" in capsys.readouterr().out


# --- PR size (REQ-63) ---------------------------------------------------------------------


@needs_git
def test_pr_size_limits(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    base = run_git(repo, "rev-parse", "HEAD")
    head = commit(repo, {f"f{i}.txt": "x\n" for i in range(15)} | {"uv.lock": "lock\n"})
    assert pr_size.main(["--base", base, "--head", head]) == 0
    assert "15 changed files" in capsys.readouterr().out
    head = commit(repo, {"f15.txt": "x\n"})
    assert pr_size.main(["--base", base, "--head", head]) == 1
    big = commit(repo, {f"f{i}.txt": None for i in range(1, 16)} | {"big.txt": "y" * 150_001})
    files, size = pr_size.measure(head, big)
    assert size > pr_size.MAX_BYTES
    assert pr_size.main(["--base", head, "--head", big]) == 1


@needs_git
def test_pr_size_counts_binaries_at_full_size(repo, monkeypatch):
    monkeypatch.chdir(repo)
    base = run_git(repo, "rev-parse", "HEAD")
    (repo / "zeros.bin").write_bytes(b"\0" * 1_000_000)  # compresses to a few KB as a patch
    head = commit(repo, {})
    files, size = pr_size.measure(base, head)
    assert files == ["zeros.bin"] and size >= 1_000_000
    assert pr_size.main(["--base", base, "--head", head]) == 1
    gone = commit(repo, {"zeros.bin": None})
    assert pr_size.measure(head, gone)[1] >= 1_000_000  # a deleted binary counts too


def test_mutation_counts_generated_mutants(tmp_path):
    pdir = tmp_path / "node"
    meta = pdir / "mutants" / "seriatim_node"
    meta.mkdir(parents=True)
    (meta / "__init__.py.meta").write_text('{"exit_code_by_key": {}}')
    (meta / "app.py.meta").write_text('{"exit_code_by_key": {"a": null, "b": 1}}')
    files = ["seriatim_node/__init__.py", "seriatim_node/app.py"]
    assert mutation.by_package(["node/" + f for f in files]) == {"node": files}
    assert mutation.generated_mutants(pdir, files[:1]) == 0
    assert mutation.generated_mutants(pdir, files) == 2
    with pytest.raises(mutation.GateError):
        mutation.generated_mutants(pdir, ["seriatim_node/missing.py"])
    (meta / "bad.py.meta").write_text('{"exit_code_by_key": []}')
    with pytest.raises(mutation.GateError):
        mutation.generated_mutants(pdir, ["seriatim_node/bad.py"])


def test_pr_size_needs_shas():
    assert pr_size.main(["--base", "main", "--head", "HEAD"]) == 1


def test_lock_files_are_excluded():
    assert pr_size.is_lock("uv.lock") and pr_size.is_lock("node/uv.lock")
    assert not pr_size.is_lock("uv.lock.txt")


# --- contract lint (REQ-63) ---------------------------------------------------------------

MINIMAL = """openapi: 3.1.0
info: {title: t, version: "1"}
paths:
  /x:
    get:
      responses:
        "200":
          description: ok
          content:
            application/json:
              schema: {$ref: "#/components/schemas/%s"}
components:
  schemas:
    A: {type: object}
"""


def test_contract_lint(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert contract_lint.main() == 0
    assert "no contract/ directory yet" in capsys.readouterr().out
    (tmp_path / "contract").mkdir()
    assert contract_lint.main() == 1
    (tmp_path / "contract" / "openapi.yaml").write_text(MINIMAL % "A")
    assert contract_lint.main() == 0
    (tmp_path / "contract" / "openapi.yaml").write_text(MINIMAL % "Missing")
    assert contract_lint.main() == 1
    assert "#/components/schemas/Missing" in capsys.readouterr().out
    (tmp_path / "contract" / "openapi.yaml").write_text("openapi: 3.1.0\n")
    assert contract_lint.main() == 1


@pytest.mark.parametrize("version", ["3.0.3", "3.1", "'3.2.0'", "3.1.0-rc"])
def test_contract_lint_requires_openapi_31(tmp_path, monkeypatch, capsys, version):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "contract").mkdir()
    doc = MINIMAL.replace("openapi: 3.1.0", f"openapi: {version}") % "A"
    (tmp_path / "contract" / "openapi.yaml").write_text(doc)
    assert contract_lint.main() == 1
    assert "openapi must be 3.1.x" in capsys.readouterr().out


def test_unresolved_refs():
    doc = {"a": [{"x": 1}], "b": {"$ref": "#/a/0"}, "c": [{"$ref": "other.yaml#/x"}]}
    assert contract_lint.unresolved_refs(doc) == ["other.yaml#/x"]
    assert contract_lint.unresolved_refs({"a~/b": 1, "r": {"$ref": "#/a~0~1b"}}) == []
    assert contract_lint.unresolved_refs({"a": [1], "r": {"$ref": "#/a/5"}}) == ["#/a/5"]


# --- private terms (REQ-63) ---------------------------------------------------------------

TERMS = private_terms.parse_terms("  CanaryHost-7f3a \n\nalice example\n")


def scan_range(repo: Path, base: str, head: str):
    gitdir = str(repo / ".git")
    commits = private_terms.commit_range(gitdir, head, base)
    found, _ = private_terms.matches(private_terms.collect(gitdir, commits, None), TERMS)
    return found


def test_parse_terms():
    assert [(r.term, r.whole_word, r.phrases) for r in TERMS] == [
        (b"alice example", False, ()),
        (b"canaryhost-7f3a", False, ()),
    ]
    assert private_terms.parse_terms("\n \n") == []


def test_parse_terms_with_whole_word_and_exceptions():
    rules = private_terms.parse_terms(
        " = MyHost !!  MyProduct MYHOST  !! myhost-docs \nexample-term\nexample-term\n"
    )
    assert [(r.term, r.whole_word, r.phrases) for r in rules] == [
        (b"example-term", False, ()),
        (b"myhost", True, (b"myhost-docs", b"myproduct myhost")),
    ]
    assert [str(r) for r in rules] == ["example-term", "=myhost"]


@pytest.mark.parametrize(
    "line, why",
    [
        ("=", "empty term"),
        ("  =   ", "empty term"),
        (" !! MyProduct myhost", "empty term"),
        ("= !! MyProduct myhost", "empty term"),
        ("myhost !!", "empty phrase"),
        ("myhost !! MyProduct myhost !!  ", "empty phrase"),
        ("myhost !!  !! MyProduct myhost", "empty phrase"),
        ("==myhost", "a term starts with '='"),
        ("= =myhost", "a term starts with '='"),
        ("myhost !! =MyProduct myhost", "a phrase starts with '='"),
        ("=myhost !!  = myhost-docs", "a phrase starts with '='"),
        ("myhost !! MyProduct", "a phrase does not contain the term"),
        ("=myhost !! MyProduct myhosts", "a phrase does not contain"),  # never a whole word
    ],
)
def test_malformed_term_lines_fail_closed(line, why):
    with pytest.raises(private_terms.ScanError, match=f"line 2: {why}"):
        private_terms.parse_terms("example-term\n" + line + "\n")


def term_matches(rules: str, text: str) -> tuple[list[str], list[str]]:
    return private_terms.matches([("blob x", text.encode())], private_terms.parse_terms(rules))


def test_substring_and_whole_word_matching():
    text = "myhosts, xmyhost, my-host"
    assert term_matches("myhost", text) == (["blob x: matches 'myhost' at byte 0, 10"], [])
    assert term_matches("=myhost", text) == ([], [])
    for edge in ("myhost", "(myhost)", "a.myhost-b", "x_myhost", "\u00e9myhost"):
        assert term_matches("=myhost", edge)[0], edge  # any non-[A-Za-z0-9] byte is a boundary
    assert term_matches("=myhost", "myhost2 2myhost")[0] == []


def test_an_exception_covers_the_occurrence():
    assert term_matches("myhost !! MyProduct myhost", "Built with MyProduct myhost.") == (
        [],
        ["blob x: 'myhost' at byte 21, inside 'myproduct myhost'"],
    )


def test_an_occurrence_next_to_an_exception_still_matches():
    rules = "=myhost !! MyProduct myhost"
    found, suppressed = term_matches(rules, "MyProduct myhost myhost")
    assert found == ["blob x: matches '=myhost' at byte 17"]
    assert suppressed == ["blob x: '=myhost' at byte 10, inside 'myproduct myhost'"]
    # the phrase must contain the occurrence, not merely sit beside it
    assert term_matches(rules, "MyProduct  myhost")[0] == ["blob x: matches '=myhost' at byte 11"]
    assert term_matches(rules, "myhost MyProduct")[0] == ["blob x: matches '=myhost' at byte 0"]


def test_several_occurrences_in_one_blob_only_some_covered():
    rules = "myhost !! MyProduct myhost !! myhost-docs"
    text = "myhost-docs, ssh myhost, MyProduct myhost, the myhost box, myhost-docs"
    found, suppressed = term_matches(rules, text)
    assert found == ["blob x: matches 'myhost' at byte 17, 47"]
    assert sorted(suppressed) == [
        "blob x: 'myhost' at byte 0, 59, inside 'myhost-docs'",
        "blob x: 'myhost' at byte 35, inside 'myproduct myhost'",
    ]


def test_case_is_ignored_on_both_the_term_and_the_phrase_side():
    found, suppressed = term_matches("MYHOST !! myproduct MyHost", "MyPRODUCT myHOST; MyHoSt")
    assert found == ["blob x: matches 'myhost' at byte 18"]
    assert suppressed == ["blob x: 'myhost' at byte 10, inside 'myproduct myhost'"]


def test_rules_are_independent_and_offsets_are_capped():
    found, suppressed = term_matches("myhost\nmyhost !! MyProduct myhost", "MyProduct myhost")
    assert found == ["blob x: matches 'myhost' at byte 10"]  # the plain rule has no exception
    assert len(suppressed) == 1
    found, _ = term_matches("example-term", "example-term " * 7)
    assert found == ["blob x: matches 'example-term' at byte 0, 13, 26, 39, 52 and 2 more"]


@needs_git
@posix_only
def test_exceptions_apply_in_a_scanned_range(repo):
    base = run_git(repo, "rev-parse", "HEAD")
    commit(repo, {"a.md": "MyProduct myhost\n", "b.md": "ssh myhost\n"})
    head = run_git(repo, "rev-parse", "HEAD")
    gitdir = str(repo / ".git")
    items = private_terms.collect(gitdir, private_terms.commit_range(gitdir, head, base), None)
    found, suppressed = private_terms.matches(
        items, private_terms.parse_terms("=myhost !! myproduct myhost")
    )
    assert len(found) == 1 and "b.md" in found[0]
    assert len(suppressed) == 1 and "a.md" in suppressed[0]


@needs_git
@posix_only
def test_scan_applies_the_rules_and_fails_closed_on_a_malformed_list(repo, monkeypatch):
    monkeypatch.setattr(private_terms, "fetch", lambda *a: None)  # the local repo stands in
    gitdir = str(repo / ".git")
    base = run_git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"a.md": "MyProduct myhost\n"})
    env = {"REPO": "o/r", "PRIVATE_TERMS": "myhost !! myproduct myhost\n"}
    pr = {**env, "EVENT": "pull_request_target", "BASE_SHA": base, "HEAD_SHA": head}
    found, suppressed, context = private_terms.scan(pr, gitdir)
    assert (found, len(suppressed), context) == ([], 1, f"{base}..{head}")
    push = {**env, "EVENT": "push", "PUSH_SHA": head, "BEFORE": "0" * 40}
    found, suppressed, context = private_terms.scan(push, gitdir)
    assert (found, len(suppressed), context) == ([], 1, f"tree {head}")
    with pytest.raises(private_terms.ScanError, match="line 1: empty phrase"):
        private_terms.scan({**pr, "PRIVATE_TERMS": "myhost !!\n"}, gitdir)
    with pytest.raises(private_terms.ScanError, match="unavailable"):
        private_terms.scan({**pr, "PRIVATE_TERMS": " \n"}, gitdir)


@needs_git
@posix_only
def test_term_added_then_deleted_is_still_found(repo):
    base = run_git(repo, "rev-parse", "HEAD")
    commit(repo, {"notes.md": "deploy to canaryhost-7f3A\n"})
    head = commit(repo, {"notes.md": "deploy somewhere\n"})
    found = scan_range(repo, base, head)
    assert len(found) == 1 and "notes.md" in found[0] and found[0].startswith("blob ")


@needs_git
@posix_only
def test_term_introduced_only_by_a_merge_resolution_is_found(repo):
    base = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "switch", "-q", "-c", "side")
    commit(repo, {"f.txt": "side\n"})
    run_git(repo, "switch", "-q", "main")
    commit(repo, {"f.txt": "main\n"})
    run_git(repo, "merge", "-q", "side", check=False)  # an add/add conflict, resolved below
    assert (repo / ".git" / "MERGE_HEAD").exists()
    (repo / "f.txt").write_text("resolved with CANARYHOST-7F3A\n")
    run_git(repo, "add", "f.txt")
    run_git(repo, "commit", "-q", "--no-edit")
    head = run_git(repo, "rev-parse", "HEAD")
    found = scan_range(repo, base, head)
    assert any("f.txt" in f for f in found)


@needs_git
@posix_only
def test_terms_in_paths_and_commit_metadata(repo):
    base = run_git(repo, "rev-parse", "HEAD")
    commit(repo, {"hosts/canaryhost-7f3a.txt": "clean\n"}, message="Alice Example did this")
    head = commit(repo, {"hosts/canaryhost-7f3a.txt": None})
    found = scan_range(repo, base, head)
    assert any(f.startswith("path hosts/canaryhost-7f3a.txt") for f in found)
    assert any(f.startswith("commit ") and "alice example" in f for f in found)
    assert not any(f.startswith("blob ") for f in found)


@needs_git
@posix_only
def test_clean_range_and_whole_tree(repo):
    base = run_git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"a/b.txt": "fine\n"})
    assert scan_range(repo, base, head) == []
    gitdir = str(repo / ".git")
    blobs, paths = private_terms.whole_tree(gitdir, head)
    assert sorted(paths) == [b"README", b"a/b.txt"] and len(blobs) == 2


@needs_git
@posix_only
def test_scan_errors(repo):
    gitdir = str(repo / ".git")
    head = run_git(repo, "rev-parse", "HEAD")
    with pytest.raises(private_terms.ScanError, match="no commits"):
        private_terms.commit_range(gitdir, head, head)
    with pytest.raises(private_terms.ScanError, match="missing"):
        private_terms.read_objects(gitdir, ["0" * 39 + "1"])
    with pytest.raises(private_terms.ScanError):
        private_terms.git(gitdir, "cat-file", "-t", "nope")


def test_report_is_padded_or_truncated_to_exactly_64_kib():
    small = private_terms.build_report(["x"], "ctx")
    assert len(small) == private_terms.REPORT_SIZE
    assert b"1 match(es)\nx\n0 suppressed by an exception\n" in small
    both = private_terms.build_report(["x"], "ctx", ["y", "z"])
    assert b"1 match(es)\nx\n2 suppressed by an exception\ny\nz\n" in both
    big = private_terms.build_report(["y" * 1000] * 100, "ctx")
    assert len(big) == private_terms.REPORT_SIZE
    assert private_terms.TRUNCATED in big


def test_encrypt_rejects_a_bad_recipient():
    with pytest.raises(private_terms.ScanError, match="recipient"):
        private_terms.encrypt("age", "not-a-recipient", b"x")


@pytest.mark.parametrize(
    "env",
    [
        {"REPO": "bad repo", "EVENT": "push"},
        {"REPO": "o/r", "EVENT": "pull_request"},
        {"REPO": "o/r", "EVENT": "pull_request_target", "BASE_SHA": "a", "HEAD_SHA": "b"},
        {"REPO": "o/r", "EVENT": "push", "PUSH_SHA": "main"},
    ],
)
def test_scan_refuses_bad_input_before_fetching(env, tmp_path):
    with pytest.raises(private_terms.ScanError):
        private_terms.scan(env, str(tmp_path / "x.git"))


@posix_only
def test_main_prints_only_the_generic_line_and_always_writes_a_report(
    tmp_path, monkeypatch, capsys
):
    fake_age = tmp_path / "age"
    fake_age.write_text("#!/bin/sh\ncat >/dev/null\nprintf 'CIPHERTEXT'\n")
    fake_age.chmod(fake_age.stat().st_mode | stat.S_IXUSR)
    report = tmp_path / "report.age"
    for k in ("PRIVATE_TERMS", "BASE_SHA", "HEAD_SHA", "PUSH_SHA", "BEFORE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("EVENT", "unknown")
    monkeypatch.setenv("REPO", "o/r")
    monkeypatch.setenv("AGE_BIN", str(fake_age))
    monkeypatch.setenv("PRIVATE_TERMS_AGE_RECIPIENT", "age1" + "q" * 58)
    monkeypatch.setenv("REPORT_PATH", str(report))
    assert private_terms.main() == 1
    assert capsys.readouterr().out == private_terms.GENERIC_FAIL + "\n"
    assert report.read_bytes() == b"CIPHERTEXT"
    monkeypatch.setenv("AGE_BIN", str(tmp_path / "missing-age"))
    assert private_terms.main() == 1
    assert capsys.readouterr().out == private_terms.GENERIC_FAIL + "\n"


def test_generic_fail_line_is_the_spec_wording():
    """REQ-63: the public failure line is fixed, names nothing, and claims no notification."""
    assert private_terms.GENERIC_FAIL == (
        "Private-terms check failed. The maintainer can decrypt the report artifact."
    )
    assert "notified" not in private_terms.GENERIC_FAIL


def test_python_is_new_enough():
    assert sys.version_info >= (3, 12)


def test_no_step_reads_the_term_list_before_another_repository_is_refused() -> None:
    text = (ROOT / ".github/workflows/private-terms.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["private-terms"]["steps"]
    refusal = steps[0]
    readers = [n for n, step in enumerate(steps) if "secrets." in str(step)]
    assert "head.repo.full_name != github.repository" in refusal["if"]
    assert refusal["run"].rstrip().endswith("exit 1")
    assert readers
    # A step with no condition of its own is skipped once the refusal has failed.
    assert not any("if" in steps[n] for n in readers)
