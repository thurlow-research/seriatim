#!/usr/bin/env python3
"""IP-literal check (SPEC REQ-51, REQ-63). Standard library only.

Scans every tracked file for IPv4 and IPv6 address literals. The only addresses allowed are
loopback (127.0.0.0/8 and ::1), the unspecified addresses (0.0.0.0 and ::), and the RFC 5737
documentation ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24). An IPv4-mapped IPv6
address (in ::ffff:0:0/96, dotted or hex) is judged by the IPv4 address it maps to. Every other
IPv6 address fails, the IPv6 documentation prefix (RFC 3849) included. A slice such as
xs[0::2] is not an address; slices are recognised within one line. Sentence punctuation
after an address, a name or dot before a dotted quad, a chain of up to 32 "label:"s in all
before an IPv6 address written with "::" ("IP:", "host.ip:", "ns:host:", "12:ns:" or hex
ones such as "a:b:", in any order; "1:2:3-x:" is labels too), and zero-padded octets don't
hide it. Brackets in a quoted string, triple quotes included, are not index brackets.
Nine or more hex groups joined by single colons (a fingerprint, a hex dump) are not an
address. A version such as v1.2.3.4 is not an address.
"""

from __future__ import annotations

import bisect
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
# The most "label:"s before an address that can't hide it (REQ-51's bound), counted once
# across V6_LABELLED_RE and parse_v6.
MAX_LABELS = 32
# The same, straight after one to 32 "label:"s such as "IP:", "host.ip:", "ns:host:" or
# "12:ns:", which V6_RE's lookbehind skips. A label is a word that may hold dots and
# hyphens, in any order with hex ones. The bound keeps a long run of labels ("a:a:a:...")
# from taking quadratic time. Hex labels left at the front of the address are peeled off
# by parse_v6, from what is left of the same budget. A label chain starts only where a run
# of word characters, dots and hyphens starts ("--ns:" is a label), never inside one:
# "1-2-3-..." and "a--a--..." are scanned once, not from every word.
LABELS = rb"(?:[.-]*\w[\w.-]*:){1,%d}?" % MAX_LABELS  # noqa: UP031
V6_LABELLED_RE = re.compile(rb"(?<![\w:.-])(" + LABELS + rb")" + V6)
# A run that a hyphen or dot ends ("1:2:3" in "_:1:2:3-x:", "::1" in "::1-x:") ends inside
# a label: the label starts at the run's last group, and a chain starts again there. This
# is matched at that one place, keeping the labels the chain used before it (one budget
# of MAX_LABELS for the whole chain), and only again if a chain reaches it with fewer used.
V6_RESTART_RE = re.compile(rb"(" + LABELS + rb")" + V6)
# A last label of hex digits alone ("fe80:", but not "eth0:" or "source:").
HEX_LABEL_RE = re.compile(rb"(?:^|:)[0-9A-Fa-f]+:$")
# The longest IPv6 literal ipaddress accepts: six groups of four hex digits and a dotted
# quad of three-digit octets (6 * 5 + 15 characters).
MAX_V6 = 45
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


QUOTES = (b'"""', b"'''", b'"', b"'")


def scan_brackets(line: bytes, quote: bytes | None) -> tuple[list[int], bytes]:
    """The brackets still open at the end of line, and the quote still open there.

    `quote` is the quote open at the line's start (b"" for none), or None to ignore quotes.
    """
    opened: list[int] = []
    i = 0
    while i < len(line):
        c = line[i : i + 1]
        if quote:
            if c == b"\\":
                i += 1  # an escaped character, the quote included
            elif line.startswith(quote, i):
                i += len(quote) - 1
                quote = b""
        elif quote is not None and c in (b'"', b"'"):
            quote = c * 3 if line.startswith(c * 3, i) else c
            i += len(quote) - 1
        elif c in (b"(", b"["):
            opened.append(i)
        elif c in (b")", b"]") and opened:
            opened.pop()
        i += 1
    return opened, quote or b""


def open_bracket(line: bytes, partial: bool = False) -> int | None:
    """The position of the innermost bracket still open at the end of line, if it is a "[".

    Brackets in a quoted string ('(', "]" or '''(''') don't count. A `partial` line (one
    whose start lies before the look-back window) may start inside a string, so each quote
    is also tried as already open. If a quote is still open at the end of the line however
    it starts (an apostrophe in prose: "don't"), quotes are ignored instead.
    """
    starts: list[bytes | None] = [b"", *(QUOTES if partial else ()), None]
    for start in starts:
        opened, quote = scan_brackets(line, start)
        if not quote:
            break
    if not opened or line[opened[-1] : opened[-1] + 1] != b"[":
        return None
    return opened[-1]


def is_slice(data: bytes, start: int, end: int) -> bool:
    """Whether data[start:end] is a slice such as xs[0::2], xs[::2] or a[b[0], 0::2].

    Only the same line is looked at.
    """
    text = data[start:end]
    # A window of the same line: no copy of the whole file per candidate.
    window = data[max(0, start - 200) : start]
    newline = window.rfind(b"\n")
    # The line starts before the window: the window may start inside a string.
    partial = newline < 0 and start > 200 and data[start - 201] != 0x0A
    before = window[newline + 1 :].rstrip(b" \t")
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
    i = open_bracket(before, partial)
    indexed = None if i is None else INDEXED_RE.search(before[:i])
    if indexed is None:
        return False
    # A space before the bracket is also prose ("see [" and an address): there, a slice
    # needs a start of one decimal digit.
    return indexed.group(1) == b"" or SPACED_SLICE_RE.fullmatch(text) is not None


def parse_v6(text: str, labels: int = MAX_LABELS) -> tuple[int, str, ipaddress.IPv6Address] | None:
    """Find the address in a hex-and-colon run: (offset in text, literal, address).

    In a run holding "::" (a final "::" included), up to `labels` "label:"s ("a:", "12:")
    are peeled off the front. The longest address wins: every place it could start is
    tried before a final ":" or "." is dropped as sentence punctuation. A run with no "::"
    is never peeled: nine or more hex groups with single colons are a fingerprint or a hex
    dump, not labels.
    """
    core = text.rstrip(".:")
    # An address can end in "::" but never in "." or a single ":", so only these ends.
    tail = text[len(core) : len(core) + 2]
    ends = [core + tail[:k] for k in range(len(tail), -1, -1)]
    offsets = [0]
    if "::" in ends[0]:
        for _ in range(labels):
            colon = core.find(":", offsets[-1])
            # A label is one or more characters, then a colon that doesn't start the
            # address's "::" (in "12:::x", "12" is a label).
            after = core[colon + 1 : colon + 3]
            if colon <= offsets[-1] or (after.startswith(":") and after != "::"):
                break
            offsets.append(colon + 1)
    for end in ends:
        for offset in offsets:
            if end.count(":", offset) > 8:
                continue  # more groups than any address: cheaper than a failed parse
            try:
                return offset, end[offset:], ipaddress.IPv6Address(end[offset:])
            except ValueError:
                continue
    return None


def parse_v4(text: str) -> ipaddress.IPv4Address | None:
    """Parse a dotted quad, zero-padded octets ("010" for 10) included."""
    for candidate in (text, ".".join(str(int(o)) for o in text.split("."))):
        try:
            return ipaddress.IPv4Address(candidate)
        except ValueError:
            continue
    return None


def restart(data: bytes, m: re.Match[bytes]) -> int | None:
    """Where the label chain in m's run starts again, if a hyphen or dot ends the run.

    finditer moves past m, and no chain starts inside a hyphenated word, so without this
    "_:1:2:3-x:" or "::1-x:" before an address would hide it. Every group of the run before
    that place is a label of the same chain.
    """
    g = m.lastindex or 1
    if data[m.end(g) : m.end(g) + 1] not in (b"-", b"."):
        return None
    return m.start(g) + m.group(g).rfind(b":") + 1


def find(data: bytes) -> list[tuple[int, str]]:
    """Return (line number, literal) for every disallowed address literal in data.

    IPv6 literals are matched first. A dotted quad inside one (::ffff:a.b.c.d) belongs to
    it, and isn't reported again on its own.
    """
    found: list[tuple[int, str]] = []
    # The IPv6 literals judged, as start -> end. A literal is at most MAX_V6 long, so only
    # that many starts can hold a given span: a constant-time check, however many there are.
    v6_spans: dict[int, int] = {}
    newlines: list[int] = []

    def judged(s: int, e: int) -> bool:
        return any(v6_spans.get(a, -1) >= e for a in range(max(0, e - MAX_V6), s + 1))

    def line_of(pos: int) -> int:
        if not newlines:
            newlines.extend(m.start() for m in re.finditer(b"\n", data))
            newlines.append(len(data))
        return bisect.bisect_left(newlines, pos) + 1

    # Each match, with the labels its chain used before it (a restart's share).
    candidates = [(m, 0) for m in V6_RE.finditer(data)]
    candidates += [(m, 0) for m in V6_LABELLED_RE.finditer(data)]
    # The fewest labels used before each place a chain started again. A chain reaching a
    # place with no fewer labels left finds nothing new there, so each place is matched a
    # bounded number of times: overlapping chains don't make the scan quadratic.
    restarted: dict[int, int] = {}
    for m, used in candidates:  # restarts are appended as the loop goes
        # The run's address, after any labels the labelled patterns matched.
        g = m.lastindex or 1
        if g == 2:
            used += m.group(1).count(b":")
            if used > MAX_LABELS:
                continue  # past the chain's budget of labels, counted from its start
        at = restart(data, m)
        if at is not None:
            # The run's groups before the restart are labels of the same chain; the empty
            # ones of a "::" are not.
            groups = data[m.start(g) : at].split(b":")[:-1]
            then = used + sum(1 for group in groups if group)
            if then < MAX_LABELS and then < restarted.get(at, MAX_LABELS):
                restarted[at] = then
                again = V6_RESTART_RE.match(data, at)
                if again is not None:
                    candidates.append((again, then))
        if judged(m.start(g), m.end(g)):
            continue  # already judged as part of a longer literal
        text = m.group(g).decode("ascii")
        if not re.search(r"[0-9A-Fa-f]", text):
            continue  # a bare "::" is punctuation, not an address
        # With no "::", a hex label straight before makes it one run of single-colon hex
        # groups: a fingerprint or a hex dump.
        if g == 2 and "::" not in text and HEX_LABEL_RE.search(m.group(1)):
            continue
        labels = MAX_LABELS - used  # one budget for the chain and parse_v6
        if is_slice(data, m.start(g), m.end(g)):
            continue
        parsed = parse_v6(text, labels)
        if parsed is None:
            continue
        offset, text, addr = parsed
        s, e = m.start(g) + offset, m.start(g) + offset + len(text)
        if judged(s, e):
            continue  # inside an address already judged, found by the other pattern
        v6_spans[s] = max(e, v6_spans.get(s, e))
        if not allowed(addr):
            found.append((line_of(m.start()), text))
    for m in V4_RE.finditer(data):
        if judged(m.start(1), m.end(1)):
            continue
        text = m.group(1).decode("ascii")
        addr4 = parse_v4(text)
        if addr4 is None:
            continue
        if not allowed(addr4):
            found.append((line_of(m.start()), text))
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
# pilot test of the main ruleset; never merged
