#!/usr/bin/env python3
"""IP-literal check (SPEC REQ-51, REQ-63). Standard library only.

Scans every tracked file for IPv4 and IPv6 address literals. The only addresses allowed are
loopback (127.0.0.0/8 and ::1), the unspecified addresses (0.0.0.0 and ::), and the RFC 5737
documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24). An IPv4-mapped IPv6
address (in ::ffff:0:0/96, dotted or hex) is judged by the IPv4 address it maps to. Every other
IPv6 address fails, the IPv6 documentation prefix (RFC 3849) included. A slice such as
xs[0::2] is not an address; slices are recognised within one line. Sentence punctuation
after an address, a name or dot before a dotted quad, a chain of up to 32 "label:"s before
an IPv6 address written with "::" ("IP:", "host.ip:", "ns:host:" or hex-only ones such as
"a:b:"), and zero-padded octets don't hide it. Nine or more hex groups joined by single
colons (a fingerprint, a hex dump) are not an address. A version such as v1.2.3.4 is not an address.
"""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import sys

ALLOWED_V4 = [
    ipaddress.ip_network(n)
    for n in ("127.0.0.0/8", "0.0.0.0/32", "192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
]
# Dotted quads, not inside a longer run of digits and dots (a trailing sentence dot is fine).
# A dot before one is fine when it follows a name (".a.b.c.d", "name.a.b.c.d"), and a
# "v" word before one makes it a version ("v1.2.3.4").
V4_RE = re.compile(rb"(?<!\d)(?<!\d\.)(?<!\b[vV])(\d{1,3}(?:\.\d{1,3}){3})(?!\d|\.\d)")
# Hex-and-colon runs (two colons at least) not touching a word character or another colon;
# checked by ipaddress. The first two groups hold no colon, so the match is linear in the
# run's length.
V6 = rb"([0-9A-Fa-f]*:[0-9A-Fa-f]*:[0-9A-Fa-f:.]*)(?![\w:])"
V6_RE = re.compile(rb"(?<![\w:.])" + V6)
# The most "label:"s before an address that can't hide it (REQ-51's bound).
MAX_LABELS = 32
# The same, straight after one to 32 "label:"s such as "IP:", "host.ip:" or "ns:host:",
# which V6_RE's lookbehind skips. A label starts with a letter or "_" and may hold dots.
# The bound keeps a long run of labels ("a:a:a:...") from taking quadratic time. Labels of
# hex digits alone are peeled off by parse_v6.
V6_LABELLED_RE = re.compile(
    rb"(?<![\w:.])(?:[A-Za-z_][\w.-]*:){1,%d}?" % MAX_LABELS + V6  # noqa: UP031
)
# A slice's start, "::" and step ("xs[0::2]", "xs[a::b]", "a[:, ::2]"). A start of four hex
# digits is an address's first group, never a slice: every global, unique-local or
# link-local IPv6 prefix starts with a four-digit group.
SLICE_RE = re.compile(rb"[0-9A-Fa-f]{0,3}::[0-9A-Fa-f]*")
DECIMAL_SLICE_RE = re.compile(rb"\d{0,3}::\d*")
SPACED_SLICE_RE = re.compile(rb"[0-9]::[0-9]*")
# A name or a closing bracket before an index bracket (xs[, xs [, f(x)[, m[0][).
INDEXED_RE = re.compile(rb"[\w\])]([ \t]*)$")


def allowed(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:  # ::ffff:a.b.c.d, in dotted or hex form
            return allowed(addr.ipv4_mapped)
        return addr.is_loopback or addr.is_unspecified
    return any(addr in n for n in ALLOWED_V4)


def open_bracket(line: bytes) -> int | None:
    """The position of the innermost "[" still open at the end of line, if that is a "["."""
    depth = 0
    for i in range(len(line) - 1, -1, -1):
        c = line[i : i + 1]
        if c in (b")", b"]"):
            depth += 1
        elif c in (b"(", b"["):
            if depth == 0:
                return i if c == b"[" else None
            depth -= 1
    return None


def is_slice(data: bytes, start: int, end: int) -> bool:
    """Whether data[start:end] is a slice such as xs[0::2], xs[::2] or a[b[0], 0::2].

    Only the same line is looked at.
    """
    text = data[start:end]
    # A window of the same line: no copy of the whole file per candidate.
    window = data[max(0, start - 200) : start]
    before = window[window.rfind(b"\n") + 1 :].rstrip(b" \t")
    after = data[end : end + 80].lstrip(b" \t")
    if after[:1] not in (b"]", b","):
        return False
    if before.endswith(b"["):
        pattern = SLICE_RE
    elif before.endswith(b","):
        pattern = DECIMAL_SLICE_RE  # after a comma, decimal only ("a[:, 0::2]")
    else:
        return False
    if not pattern.fullmatch(text):
        return False
    # The bracket it sits in is an index bracket, unlike one around an address in a URL or
    # a list.
    i = open_bracket(before)
    indexed = None if i is None else INDEXED_RE.search(before[:i])
    if indexed is None:
        return False
    # A space before the bracket is also prose ("see [" and an address): there, a slice
    # needs a start of one decimal digit.
    return indexed.group(1) == b"" or SPACED_SLICE_RE.fullmatch(text) is not None


def parse_v6(text: str) -> tuple[int, str, ipaddress.IPv6Address] | None:
    """Find the address in a hex-and-colon run: (offset in text, literal, address).

    Sentence punctuation after the address is dropped. In a run holding "::", up to
    MAX_LABELS "label:"s of any kind ("a:", "12:"), counted from the run's start, are
    peeled off the front, longest address first. A run with no "::" is never peeled: nine
    or more hex groups with single colons are a fingerprint or a hex dump, not labels.
    """
    core = text.rstrip(".:")
    # An address can end in "::" but never in "." or a single ":", so only these ends.
    tail = text[len(core) : len(core) + 2]
    ends = [core + tail[:k] for k in range(len(tail), -1, -1)]
    labels = MAX_LABELS if "::" in core else 0
    offset = 0
    for _ in range(labels + 1):
        for end in ends:
            try:
                return offset, end[offset:], ipaddress.IPv6Address(end[offset:])
            except ValueError:
                continue
        colon = core.find(":", offset)
        # A label is one or more characters, then a colon that doesn't start the address's
        # "::" (in "12:::x", "12" is a label).
        after = core[colon + 1 : colon + 3]
        if colon <= offset or (after.startswith(":") and after != "::"):
            return None
        offset = colon + 1
    return None


def parse_v4(text: str) -> ipaddress.IPv4Address | None:
    """Parse a dotted quad, zero-padded octets ("010" for 10) included."""
    for candidate in (text, ".".join(str(int(o)) for o in text.split("."))):
        try:
            return ipaddress.IPv4Address(candidate)
        except ValueError:
            continue
    return None


def find(data: bytes) -> list[tuple[int, str]]:
    """Return (line number, literal) for every disallowed address literal in data.

    IPv6 literals are matched first. A dotted quad inside one (::ffff:a.b.c.d) belongs to
    it, and isn't reported again on its own.
    """
    found: list[tuple[int, str]] = []
    v6_spans: list[tuple[int, int]] = []
    candidates = list(V6_RE.finditer(data)) + list(V6_LABELLED_RE.finditer(data))
    for m in candidates:
        if any(a <= m.start(1) and m.end(1) <= b for a, b in v6_spans):
            continue  # already judged as part of a longer literal
        text = m.group(1).decode("ascii")
        if not re.search(r"[0-9A-Fa-f]", text):
            continue  # a bare "::" is punctuation, not an address
        if is_slice(data, m.start(1), m.end(1)):
            continue
        parsed = parse_v6(text)
        if parsed is None:
            continue
        offset, text, addr = parsed
        s, e = m.start(1) + offset, m.start(1) + offset + len(text)
        if any(a <= s and e <= b for a, b in v6_spans):
            continue  # inside an address already judged, found by the other pattern
        v6_spans.append((s, e))
        if not allowed(addr):
            found.append((data.count(b"\n", 0, m.start()) + 1, text))
    for m in V4_RE.finditer(data):
        if any(a <= m.start(1) and m.end(1) <= b for a, b in v6_spans):
            continue
        text = m.group(1).decode("ascii")
        addr4 = parse_v4(text)
        if addr4 is None:
            continue
        if not allowed(addr4):
            found.append((data.count(b"\n", 0, m.start()) + 1, text))
    return sorted(found)


GITLINK, SYMLINK = "160000", "120000"


def tracked_files() -> list[str]:
    """Every tracked regular file under the current directory (main() moves to the top).

    Submodules and symlinks are skipped (a symlink's target is either tracked itself or
    outside the repository), and so is a tracked file deleted from the working tree.
    """
    r = subprocess.run(["git", "ls-files", "-s", "-z"], capture_output=True, check=True)
    paths: list[str] = []
    for entry in r.stdout.split(b"\0"):
        if not entry:
            continue
        info, _, raw = entry.partition(b"\t")
        mode = info.split(b" ", 1)[0].decode("ascii")
        path = os.fsdecode(raw)
        if mode in (GITLINK, SYMLINK) or path in paths[-1:] or not os.path.isfile(path):
            continue  # paths[-1:]: an unmerged file is listed once per stage
        paths.append(path)
    return paths


def shown(path: str) -> str:
    """A path as printable text, an undecodable byte shown as an escape."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")


def main() -> int:
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, check=True)
    # Scan the whole repository, wherever this runs from.
    os.chdir(os.fsdecode(top.stdout.rstrip(b"\n")))
    bad = 0
    for path in tracked_files():
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            print(f"::error file={shown(path)}::cannot read: {e.strerror}")
            bad += 1
            continue
        for line, literal in find(data):
            where = f"file={shown(path)},line={line}"
            print(f"::error {where}::IP literal {literal} is not allowed (REQ-51)")
            bad += 1
    if bad:
        print(
            f"{bad} disallowed IP literal(s). Allowed: loopback, 0.0.0.0, :: and the RFC 5737 "
            "documentation ranges."
        )
        return 1
    print("no disallowed IP literals")
    return 0


if __name__ == "__main__":
    sys.exit(main())
