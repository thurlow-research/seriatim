"""`exposure.py` (TD-slice-4a §2.1): the check's combining rule and the monitor (X1), the
listings that can't be verified (X2), the bounds on timeouts (X3), incomplete checks and
staleness (X4), and the real address list and probe on each OS of the test matrix (X8).

The tests without a TD mark cover what S4a-3's X6 and X9 test again through the app: the
monitor's schedule, its `Retry-After` and its lines, and the test-mode fixture.

No IPv6 literal appears here (the `ip-literals` check, REQ-51, allows only `::1`): the
documentation and link-local addresses are built from integers.
"""

from __future__ import annotations

import asyncio
import errno
import json
import math
import socket
import sys
import threading
import time
from collections.abc import Callable
from functools import partial
from ipaddress import IPv4Address, IPv6Address

import anyio
import pytest
from harness import LOOPBACK, TIMING_BOUND_S, WAIT_S, timer_slack

from seriatim_node import exposure
from seriatim_node.app import ErrorCode, RequestLog
from seriatim_node.exposure import (
    EXPOSED_MESSAGE,
    PROBE_THREADS,
    UNVERIFIED_MESSAGE,
    Address,
    CheckResult,
    Exposure,
    ExposureMonitor,
    ListingError,
    Outcome,
    check_bound_s,
    errno_name,
    fixture_source,
    probe,
    probes_bound_s,
    run_check,
    system_addresses,
)

DOC6 = 0x20010DB8 << 96  # the IPv6 documentation prefix (RFC 3849)
LINK_LOCAL = 0xFE80 << 112  # the IPv6 link-local prefix
IPV4_LINK_LOCAL = IPv4Address((169 << 24) | (254 << 16) | 0x0101)  # in 169.254/16
A = Address(IPv4Address("192.0.2.10"))
B = Address(IPv4Address("192.0.2.11"))
C = Address(IPv4Address("192.0.2.12"))
PORT = 11435


def v6(n: int) -> str:
    return str(IPv6Address(n))


class FakeIP:
    def __init__(self, ip: object) -> None:
        self.ip = ip


class FakeAdapter:
    def __init__(self, *ips: object) -> None:
        self.ips = [FakeIP(ip) for ip in ips]


def table_probe(table: dict[Address, Outcome], seen: list[Address] | None = None):
    """A probe that answers from `table`, `REFUSED` for an address it doesn't name."""

    def fake(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        assert (port, timeout_s) == (PORT, 1.0)  # check()'s default timeout
        if seen is not None:
            seen.append(address)
        return table.get(address, Outcome.REFUSED), ""

    return fake


def check(list_addresses, probe_fn, *, timeout_s: float = 1.0, clock=time.monotonic):
    return anyio.run(
        partial(run_check, list_addresses, probe_fn, port=PORT, timeout_s=timeout_s, clock=clock)
    )


class Clock:
    """An injected monotonic clock."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def result(
    state: Exposure, started_at: float, reason: str = "refused", took: float = 0.0
) -> CheckResult:
    return CheckResult(state, reason, 1, (), (), started_at, started_at + took)


def monitor_of(results, clock: Clock, *, timeout_s: float = 5.0, took: float = 0.0, **kw):
    """A monitor over a check that returns `results` in turn, each taking `took` on `clock`."""
    it = iter(results)

    async def fake_check() -> CheckResult:
        r = next(it)
        if isinstance(r, BaseException):
            raise r
        clock.now += took
        return r

    log = RequestLog("INFO", "node-a")
    return ExposureMonitor(fake_check, log, port=PORT, probe_timeout_s=timeout_s, clock=clock, **kw)


def lines(capsys) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def listed(*addresses: Address) -> Callable[[], list[Address]]:
    return lambda: list(addresses)


# --- X1: exposed ------------------------------------------------------------------------------


@pytest.mark.td("X1")
def test_one_connected_address_makes_the_node_exposed(capsys):
    ticks = iter([10.0, 12.5])
    r = check(listed(A, B, C), table_probe({B: Outcome.CONNECTED}), clock=lambda: next(ticks))
    assert (r.started_at, r.finished_at) == (10.0, 12.5)
    assert (r.state, r.reason, r.probed, r.exposed, r.failed) == (
        Exposure.EXPOSED,
        "connected",
        3,
        (B,),
        (),
    )
    # Exposed wins over uncertain (Q7). On the monitor's clock, so the result isn't stale.
    clock = Clock()
    r = check(listed(A, B, C), table_probe({B: Outcome.CONNECTED, C: Outcome.TIMEOUT}), clock=clock)
    assert (r.state, r.reason, r.exposed, r.failed) == (
        Exposure.EXPOSED,
        "connected",
        (B,),
        ((C, Outcome.TIMEOUT, ""),),
    )

    monitor = monitor_of([r], clock)
    anyio.run(monitor.first_check)
    assert monitor.current() is Exposure.EXPOSED
    assert monitor.refusal() == exposure.Refusal(ErrorCode.OLLAMA_EXPOSED, EXPOSED_MESSAGE, None)
    assert monitor.health_reason() == "ollama_exposed"
    [line] = lines(capsys)
    assert line == {
        "ts": line["ts"],
        "level": "ERROR",
        "event": "exposure",
        "state": "exposed",
        "reason": "connected",
        "port": PORT,
        "probed": 3,
        "exposed": ["192.0.2.11"],
        "failed": [{"address": "192.0.2.12", "outcome": "timeout", "errno": ""}],
        "node": "node-a",
    }


# --- X2: listings that can't be verified --------------------------------------------------------


def adapters(monkeypatch, *entries: object) -> None:
    monkeypatch.setattr(exposure.ifaddr, "get_adapters", lambda: [FakeAdapter(*entries)])


@pytest.mark.td("X2")
@pytest.mark.parametrize(
    "entries",
    [
        pytest.param((), id="empty"),
        pytest.param(("127.0.0.1", "127.0.0.2", ("::1", 0, 0)), id="loopback-only"),
        pytest.param(("192.0.2.10", (v6(LINK_LOCAL | 0x10), 0, 0)), id="link-local-scope-0"),
        pytest.param(
            ("192.0.2.10", (v6(LINK_LOCAL | (5 << 96) | 0x10), 0, 7)), id="kame-index-differs"
        ),
        pytest.param(("192.0.2.10", 42), id="not-an-address"),
        pytest.param(("192.0.2.10", (v6(DOC6 | 1), 0)), id="short-tuple"),
        pytest.param(("192.0.2.10", (v6(DOC6 | 1), 0, "2")), id="scope-not-int"),
        pytest.param(("192.0.2.10", (v6(DOC6 | 1), 0, True)), id="scope-bool"),
        pytest.param(("192.0.2.10", (v6(DOC6 | 1), 0, -1)), id="scope-negative"),
        pytest.param(("192.0.2.10", (1, 0, 0)), id="v6-text-not-str"),
        pytest.param(("192.0.2.10", (v6(DOC6 | 1) + "%eth0", 0, 0)), id="v6-text-zoned"),
        pytest.param(("192.0.2.10", "192.0.2.300"), id="v4-unparseable"),
    ],
)
def test_a_listing_that_cant_be_trusted_is_unverified(monkeypatch, entries):
    adapters(monkeypatch, *entries)
    with pytest.raises(ListingError):
        system_addresses()
    seen: list[Address] = []
    r = check(system_addresses, table_probe({}, seen))
    assert (r.state, r.reason, r.probed, r.exposed, r.failed) == (
        Exposure.UNVERIFIED,
        "listing_failed",
        0,
        (),
        (),
    )
    assert seen == []


def listing_error(fn: Callable[[], object]) -> str:
    with pytest.raises(ListingError) as info:
        fn()
    return str(info.value)


@pytest.mark.td("X2")
def test_each_listing_failure_says_why_without_an_address(monkeypatch, tmp_path):
    cases = [
        ((), "no non-loopback address"),
        (((v6(LINK_LOCAL | 0x10), 0, 0),), "a link-local address has no interface index"),
        (
            ((v6(LINK_LOCAL | (5 << 96) | 0x10), 0, 7),),
            "a link-local address has two different interface indices",
        ),
        (((v6(DOC6 | 1), 0),), "an interface address could not be parsed"),
        (((v6(DOC6 | 1) + "%eth0", 0, 0),), "an interface address could not be parsed"),
        (("192.0.2.300",), "an interface address could not be parsed"),
    ]
    for entries, message in cases:
        adapters(monkeypatch, *entries)
        assert listing_error(system_addresses) == message

    def boom() -> list[Address]:
        raise RuntimeError("192.0.2.10")

    monkeypatch.setattr(exposure.ifaddr, "get_adapters", boom)
    assert listing_error(system_addresses) == "the interfaces could not be listed"
    assert listing_error(lambda: anyio.run(exposure._list, boom, 1.0)) == (
        "the addresses could not be listed"
    )
    assert listing_error(lambda: anyio.run(exposure._list, listed(), 1.0)) == (
        "no address listed in time"
    )
    path = tmp_path / "exposure.json"
    path.write_text('{"listing": "error"}', encoding="utf-8")
    assert listing_error(lambda: exposure.read_fixture(path)) == "the fixture fails the listing"
    path.write_text('{"listing": "ok"}', encoding="utf-8")
    assert listing_error(lambda: exposure.read_fixture(path)) == (
        "the exposure fixture could not be read"
    )


@pytest.mark.td("X2")
@pytest.mark.parametrize(
    "error", [ListingError("no"), RuntimeError("192.0.2.10"), OSError(errno.EACCES, "denied")]
)
def test_a_listing_that_raises_is_unverified(error):
    def failing() -> list[Address]:
        raise error

    r = check(failing, table_probe({}))
    assert (r.state, r.reason, r.probed) == (Exposure.UNVERIFIED, "listing_failed", 0)


@pytest.mark.td("X2")
def test_ifaddr_raising_is_a_listing_failure(monkeypatch):
    def broken():
        raise OSError(errno.ENOMEM, "getifaddrs")

    monkeypatch.setattr(exposure.ifaddr, "get_adapters", broken)
    with pytest.raises(ListingError, match="could not be listed"):
        system_addresses()
    assert check(system_addresses, table_probe({})).reason == "listing_failed"


@pytest.mark.td("X2")
def test_a_listing_that_blocks_is_abandoned_at_the_deadline():
    timeout_s = 0.3
    release = threading.Event()
    finished = threading.Event()

    def hung() -> list[Address]:
        release.wait(WAIT_S)
        finished.set()
        return [A]

    try:
        t0 = time.perf_counter()
        r = check(hung, table_probe({}), timeout_s=timeout_s)
        elapsed = time.perf_counter() - t0
        assert not finished.is_set()  # the check ended before the listing did
    finally:
        release.set()
    assert (r.state, r.reason, r.probed) == (Exposure.UNVERIFIED, "listing_failed", 0)
    assert timeout_s - timer_slack() <= elapsed < timeout_s + TIMING_BOUND_S
    assert finished.wait(WAIT_S)


class Hung:
    """A listing held until `release` is set, recording each thread it runs in; `started` is
    set once it runs."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.threads: list[threading.Thread] = []

    def __call__(self) -> list[Address]:
        self.threads.append(threading.current_thread())
        self.started.set()
        self.release.wait(WAIT_S)
        return [A]


@pytest.mark.td("X2")
def test_a_hung_listing_holds_one_daemon_thread_and_is_never_started_twice(monkeypatch):
    """#159: the listing runs in a daemon thread, so a hung one can't hold up the
    interpreter's exit, and a check that comes while it still runs is `listing_failed` at
    once, starting no other thread. The thread ends after its check's event loop has closed,
    without an error; once it has ended, the listing runs again."""
    errors: list[object] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    hung = Hung()
    probe = table_probe({A: Outcome.REFUSED})
    try:
        first = check(hung, probe, timeout_s=0.2)
        assert hung.started.wait(WAIT_S)  # its thread may start after the check has ended
        t0 = time.perf_counter()
        second = check(hung, probe, timeout_s=1.0)
        elapsed = time.perf_counter() - t0
        (thread,) = hung.threads  # the second check started none
        assert thread.daemon and thread.is_alive()
        assert thread.name == "seriatim-exposure-listing"
        with pytest.raises(ListingError, match="^an earlier listing is still running$"):
            anyio.run(exposure._list_in_daemon, hung)
    finally:
        hung.release.set()
    assert (first.reason, second.reason) == ("listing_failed", "listing_failed")
    assert elapsed < TIMING_BOUND_S  # refused at once, not at its 1 s deadline
    thread.join(WAIT_S)
    assert not thread.is_alive() and errors == []
    third = check(hung, probe)
    assert (third.state, len(hung.threads)) == (Exposure.LOCAL_ONLY, 2)
    assert hung.threads[1].daemon and hung.threads[1] is not thread


@pytest.mark.td("X2")
def test_a_hung_listing_that_ends_while_its_loop_runs_frees_the_next_check(monkeypatch):
    """#164, the recovery path: a listing abandoned at its deadline ends while the same event
    loop still runs. Its hand-back sets an event nobody waits for, without an error, and the
    next check on that loop lists again."""
    errors: list[object] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    hung = Hung()
    probe = table_probe({A: Outcome.REFUSED})

    async def main() -> list[CheckResult]:
        results = [await run_check(hung, probe, port=PORT, timeout_s=0.2, clock=time.monotonic)]
        assert await anyio.to_thread.run_sync(hung.started.wait, WAIT_S)
        results.append(await run_check(hung, probe, port=PORT, timeout_s=1.0, clock=time.monotonic))
        hung.release.set()
        (thread,) = hung.threads
        await anyio.to_thread.run_sync(thread.join, WAIT_S)
        assert not thread.is_alive() and hung not in exposure._LISTING
        await anyio.sleep(0)  # the loop runs the queued hand-back
        results.append(await run_check(hung, probe, port=PORT, timeout_s=1.0, clock=time.monotonic))
        return results

    try:
        first, second, third = anyio.run(main)
    finally:
        hung.release.set()
    assert (first.reason, second.reason) == ("listing_failed", "listing_failed")
    assert (third.state, len(hung.threads), errors) == (Exposure.LOCAL_ONLY, 2, [])


@pytest.mark.td("X2")
def test_a_listing_that_ends_after_its_loop_has_stopped_hands_back_without_waiting(
    monkeypatch,
):
    """#164: a listing that ends once its event loop has stopped but before it is closed. A
    hand-back that waited for the loop to run it would hang the thread for ever; it is queued
    instead, the thread ends, and closing the loop drops it."""
    errors: list[object] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)
    hung = Hung()
    loop = asyncio.new_event_loop()
    try:
        r = loop.run_until_complete(
            run_check(hung, table_probe({}), port=PORT, timeout_s=0.2, clock=time.monotonic)
        )
        assert hung.started.wait(WAIT_S)
        (thread,) = hung.threads
        assert not loop.is_running() and not loop.is_closed()  # stopped, not closed
        hung.release.set()
        thread.join(WAIT_S)
        assert not thread.is_alive()  # it handed back without waiting for the loop
    finally:
        hung.release.set()
        loop.close()
    assert (r.state, r.reason) == (Exposure.UNVERIFIED, "listing_failed")
    assert hung not in exposure._LISTING and errors == []


@pytest.mark.td("X2")
def test_a_listing_that_raises_a_base_exception_is_unverified(monkeypatch):
    """#159: a `BaseException` ends the listing's own thread, which reports it; the check is
    `listing_failed`, and the next listing is started."""
    errors: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", errors.append)

    class Stop(BaseException):
        pass

    threads: list[threading.Thread] = []

    def stops() -> list[Address]:
        threads.append(threading.current_thread())
        raise Stop

    for _ in range(2):
        r = check(stops, table_probe({}))
        assert (r.state, r.reason) == (Exposure.UNVERIFIED, "listing_failed")
    for thread in threads:
        thread.join(WAIT_S)  # it reports the exception after it has handed back
    assert [e.exc_type for e in errors] == [Stop, Stop]


@pytest.mark.td("X2")
def test_a_thread_that_cant_start_leaves_the_next_listing_free(monkeypatch):
    """#159: when the listing's thread can't be started, the check is `listing_failed`, and
    the listing isn't left marked as running: the next check lists again."""
    start = threading.Thread.start
    fails = [True]

    def start_once_failing(self: threading.Thread) -> None:
        if fails.pop() if fails else False:
            raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", start_once_failing)
    lister = listed(A)  # the same listing both times, as `system_addresses` is
    first = check(lister, table_probe({}))
    assert (first.state, first.reason) == (Exposure.UNVERIFIED, "listing_failed")
    assert lister not in exposure._LISTING
    second = check(lister, table_probe({}))
    assert second.reason != "listing_failed"


@pytest.mark.td("X2")
def test_the_listing_thread_hands_back_its_result_or_its_exception():
    """#159: what the listing returns, or the exception it raised, itself."""
    error = OSError(errno.EACCES, "denied")

    def fails() -> list[Address]:
        raise error

    assert anyio.run(exposure._list_in_daemon, listed(A, B)) == [A, B]
    with pytest.raises(OSError) as e:
        anyio.run(exposure._list_in_daemon, fails)
    assert e.value is error


@pytest.mark.td("X2")
def test_an_empty_list_is_unverified():
    r = check(listed(), table_probe({}))
    assert (r.state, r.reason) == (Exposure.UNVERIFIED, "listing_failed")


@pytest.mark.td("X2")
def test_a_kame_form_address_is_normalised_and_probed(monkeypatch):
    embedded = v6(LINK_LOCAL | (5 << 96) | 0x10)  # the index 5 in the second group
    same = v6(LINK_LOCAL | (9 << 96) | 0x20)  # the index in both places
    adapters(monkeypatch, (embedded, 0, 0), (same, 0, 9))
    expected = [
        Address(IPv6Address(LINK_LOCAL | 0x10), 5),
        Address(IPv6Address(LINK_LOCAL | 0x20), 9),
    ]
    assert system_addresses() == expected
    assert str(expected[0]) == f"{IPv6Address(LINK_LOCAL | 0x10)}%5"
    seen: list[Address] = []
    r = check(system_addresses, table_probe({}, seen))
    assert sorted(seen, key=Address.sort_key) == expected
    assert (r.state, r.probed) == (Exposure.LOCAL_ONLY, 2)


@pytest.mark.td("X2")
def test_the_list_keeps_every_non_loopback_address_once_in_numeric_order(monkeypatch):
    link_local = (v6(LINK_LOCAL | 0x10), 0, 3)
    monkeypatch.setattr(
        exposure.ifaddr,
        "get_adapters",
        lambda: [
            FakeAdapter("127.0.0.1", ("::1", 0, 0), "192.0.2.10", link_local),
            FakeAdapter("192.0.2.9", str(IPV4_LINK_LOCAL), (v6(DOC6 | 1), 0, 4), link_local),
            FakeAdapter("192.0.2.10", (v6(LINK_LOCAL | 0x10), 0, 2)),
        ],
    )
    assert system_addresses() == [
        Address(IPV4_LINK_LOCAL),  # IPv4 link-local is kept
        Address(IPv4Address("192.0.2.9")),  # numeric order, not text order
        Address(IPv4Address("192.0.2.10")),  # once
        Address(IPv6Address(DOC6 | 1)),  # a global address: the scope id is not kept
        Address(IPv6Address(LINK_LOCAL | 0x10), 2),  # the same address on two interfaces
        Address(IPv6Address(LINK_LOCAL | 0x10), 3),
    ]
    assert str(Address(IPv6Address(DOC6 | 1))) == v6(DOC6 | 1)


@pytest.mark.td("X2")
def test_an_unverified_result_refuses_with_the_time_to_the_next_check(capsys):
    r = check(listed(), table_probe({}), clock=Clock(1000.0))
    assert r.started_at == r.finished_at == 1000.0
    clock = Clock(1000.0)
    monitor = monitor_of([r], clock)
    anyio.run(monitor.first_check)
    clock.now = 1012.5  # the next check is due at 1030
    assert monitor.current() is Exposure.UNVERIFIED
    assert monitor.refusal() == exposure.Refusal(
        ErrorCode.EXPOSURE_UNVERIFIED, UNVERIFIED_MESSAGE, 18
    )
    assert monitor.health_reason() == "exposure_unverified"
    [line] = lines(capsys)
    assert (line["level"], line["state"], line["reason"], line["probed"]) == (
        "WARNING",
        "unverified",
        "listing_failed",
        0,
    )
    assert "error" not in line


# --- X3: timeouts and the check's bound ----------------------------------------------------------


@pytest.mark.td("X3")
def test_one_probe_timing_out_makes_the_check_unverified():
    r = check(listed(A, B, C), table_probe({B: Outcome.TIMEOUT}))
    assert (r.state, r.reason, r.probed, r.exposed, r.failed) == (
        Exposure.UNVERIFIED,
        "probe_timeout",
        3,
        (),
        ((B, Outcome.TIMEOUT, ""),),
    )


@pytest.mark.td("X3")
def test_a_link_local_timeout_is_discounted_once_another_address_answers():
    # S4a-R18 (Q18): a macOS node's own `utun` link-local addresses never answer.
    l1 = Address(IPv6Address(LINK_LOCAL | 0x10), 4)
    l2 = Address(IPv6Address(LINK_LOCAL | 0x11), 5)
    doc = Address(
        IPv6Address((0x20010DB8 << 96) | 1)
    )  # in the IPv6 documentation prefix, not link-local
    v4_link_local = Address(IPV4_LINK_LOCAL)
    ll_timeouts = {l1: Outcome.TIMEOUT, l2: Outcome.TIMEOUT}

    # Every other address refused: a pass, with the timeouts still listed.
    r = check(listed(A, l1, l2), table_probe(ll_timeouts))
    assert (r.state, r.reason, r.probed, r.exposed, r.failed) == (
        Exposure.LOCAL_ONLY,
        "refused",
        3,
        (),
        ((l1, Outcome.TIMEOUT, ""), (l2, Outcome.TIMEOUT, "")),
    )
    # Another address accepted: still exposed (Q7).
    r = check(listed(A, l1), table_probe({A: Outcome.CONNECTED, l1: Outcome.TIMEOUT}))
    assert (r.state, r.reason, r.exposed) == (Exposure.EXPOSED, "connected", (A,))
    # Nothing answered definitely: unverified.
    r = check(listed(l1, l2), table_probe(ll_timeouts))
    assert (r.state, r.reason) == (Exposure.UNVERIFIED, "probe_timeout")
    # Only IPv6 link-local timeouts are discounted: an IPv6 or IPv4 address that isn't
    # link-local, or an IPv4 link-local one, still makes the check unverified.
    for other in (doc, v4_link_local, B):
        r = check(listed(A, l1, other), table_probe({**ll_timeouts, other: Outcome.TIMEOUT}))
        assert (r.state, r.reason) == (Exposure.UNVERIFIED, "probe_timeout"), other
    # An ERROR on a link-local address is not discounted (Q5).
    r = check(listed(A, l1), table_probe({l1: Outcome.ERROR}))
    assert (r.state, r.reason) == (Exposure.UNVERIFIED, "probe_error")


def named_probe(table: dict[Address, tuple[Outcome, str]]):
    """A probe that answers from `table`, with the errno name, `REFUSED` for the rest."""

    def fake(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        return table.get(address, (Outcome.REFUSED, ""))

    return fake


@pytest.mark.td("X3")
@pytest.mark.parametrize("name", sorted(exposure.NET_DOWN))
def test_a_link_local_address_on_a_down_interface_is_discounted_like_a_timeout(name):
    # #199 (S4a-R18 extended): a Mac's `nan0` is down but keeps its link-local address, and a
    # probe of it fails at once with ENETDOWN.
    l1 = Address(IPv6Address(LINK_LOCAL | 0x10), 4)
    l2 = Address(IPv6Address(LINK_LOCAL | 0x11), 5)
    doc = Address(IPv6Address((0x20010DB8 << 96) | 1))
    down = (Outcome.ERROR, name)

    # Another address refused: a pass, with the error still listed.
    r = check(listed(A, l1, l2), named_probe({l1: down, l2: (Outcome.TIMEOUT, "")}))
    assert (r.state, r.reason, r.probed, r.exposed, r.failed) == (
        Exposure.LOCAL_ONLY,
        "refused",
        3,
        (),
        ((l1, Outcome.ERROR, name), (l2, Outcome.TIMEOUT, "")),
    )
    # Another address accepted: still exposed.
    r = check(listed(A, l1), named_probe({A: (Outcome.CONNECTED, ""), l1: down}))
    assert (r.state, r.reason, r.exposed) == (Exposure.EXPOSED, "connected", (A,))
    # Nothing answered definitely: unverified.
    r = check(listed(l1, l2), named_probe({l1: down, l2: down}))
    assert (r.state, r.reason) == (Exposure.UNVERIFIED, "probe_error")
    # The interface-down error on an address that isn't IPv6 link-local still counts.
    for other in (doc, Address(IPV4_LINK_LOCAL), B):
        r = check(listed(A, l1, other), named_probe({l1: down, other: down}))
        assert (r.state, r.reason) == (Exposure.UNVERIFIED, "probe_error"), other
    # Any other error on a link-local address still counts.
    for other_name in ("EHOSTUNREACH", "ENETUNREACH", "EADDRNOTAVAIL", "OSError", ""):
        r = check(listed(A, l1), named_probe({l1: (Outcome.ERROR, other_name)}))
        assert (r.state, r.reason) == (Exposure.UNVERIFIED, "probe_error"), other_name


def blocking_probe(blocked: Address, release: threading.Event):
    def fake(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        if address == blocked:
            release.wait(WAIT_S + 10 * TIMING_BOUND_S)
        return Outcome.REFUSED, ""

    return fake


@pytest.mark.td("X3")
def test_a_link_local_address_never_probed_is_never_discounted(monkeypatch):
    # §2.1 step 3: an address still queued at the probes' deadline was never probed, so it
    # counts even where S4a-R18 would discount a link-local probe that ran and timed out.
    monkeypatch.setattr(exposure, "PROBE_THREADS", 1)  # A, then l1 holds the only thread
    timeout_s = 0.2
    l1 = Address(IPv6Address(LINK_LOCAL | 0x10), 4)
    l2 = Address(IPv6Address(LINK_LOCAL | 0x11), 5)
    release = threading.Event()
    try:
        r = check(listed(A, l1, l2), blocking_probe(l1, release), timeout_s=timeout_s)
    finally:
        release.set()
    assert (r.state, r.reason, r.failed) == (
        Exposure.UNVERIFIED,
        "probe_timeout",
        ((l1, Outcome.TIMEOUT, ""), (l2, Outcome.TIMEOUT, exposure.NOT_STARTED)),
    )
    # The same with nothing left queued: the started link-local timeout is discounted.
    release = threading.Event()
    try:
        r = check(listed(A, l1), blocking_probe(l1, release), timeout_s=timeout_s)
    finally:
        release.set()
    assert (r.state, r.reason, r.failed) == (
        Exposure.LOCAL_ONLY,
        "refused",
        ((l1, Outcome.TIMEOUT, ""),),
    )


@pytest.mark.td("X3")
def test_a_probe_that_never_returns_is_a_timeout_at_the_probes_bound():
    timeout_s = 0.2
    bound = probes_bound_s(timeout_s)
    assert bound == 2 * timeout_s + 1
    listed_at: list[float] = []

    def listing() -> list[Address]:
        listed_at.append(time.perf_counter())
        return [A, B, C]

    release = threading.Event()
    try:
        r = check(listing, blocking_probe(B, release), timeout_s=timeout_s)
        elapsed = time.perf_counter() - listed_at[0]
    finally:
        release.set()
    assert (r.state, r.reason, r.probed, r.failed) == (
        Exposure.UNVERIFIED,
        "probe_timeout",
        3,
        ((B, Outcome.TIMEOUT, ""),),
    )
    assert bound - timer_slack() <= elapsed < bound + TIMING_BOUND_S


@pytest.mark.td("X3")
def test_a_slow_listing_and_a_hung_probe_end_within_the_checks_bound():
    assert (check_bound_s(5), check_bound_s(30)) == (16, 91)
    timeout_s = 4 * TIMING_BOUND_S
    listing_s = timeout_s - 2 * TIMING_BOUND_S

    def slow_listing() -> list[Address]:
        time.sleep(listing_s)
        return [A, B]

    release = threading.Event()
    try:
        t0 = time.perf_counter()
        r = check(slow_listing, blocking_probe(B, release), timeout_s=timeout_s)
        elapsed = time.perf_counter() - t0
    finally:
        release.set()
    assert (r.state, r.reason, r.failed) == (
        Exposure.UNVERIFIED,
        "probe_timeout",
        ((B, Outcome.TIMEOUT, ""),),
    )
    assert listing_s + probes_bound_s(timeout_s) - timer_slack() <= elapsed
    assert elapsed < check_bound_s(timeout_s) + TIMING_BOUND_S


@pytest.mark.td("X3")
def test_at_most_32_probes_run_at_once():
    addresses = [Address(IPv4Address("192.0.2.1") + i) for i in range(70)]
    lock = threading.Lock()
    running = 0
    peak = 0

    def counting(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.1)
        with lock:
            running -= 1
        return Outcome.REFUSED, ""

    r = check(listed(*addresses), counting, timeout_s=2.0)
    assert (r.state, r.probed) == (Exposure.LOCAL_ONLY, 70)
    assert PROBE_THREADS == 32
    assert peak == 32


# --- X4: incomplete checks and staleness ------------------------------------------------------


@pytest.mark.td("X4")
def test_a_probe_error_makes_the_check_unverified():
    def failing(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        if address == B:
            return Outcome.ERROR, "EADDRNOTAVAIL"
        return Outcome.REFUSED, ""

    r = check(listed(A, B, C), failing)
    assert (r.state, r.reason, r.probed, r.failed) == (
        Exposure.UNVERIFIED,
        "probe_error",
        3,
        ((B, Outcome.ERROR, "EADDRNOTAVAIL"),),
    )
    # A timeout is named before an error.
    r = check(listed(A, B, C), table_probe({A: Outcome.ERROR, C: Outcome.TIMEOUT}))
    assert (r.reason, [f[1] for f in r.failed]) == (
        "probe_timeout",
        [Outcome.ERROR, Outcome.TIMEOUT],
    )


@pytest.mark.td("X4")
def test_a_probe_that_raises_is_an_error():
    def raising(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        if address == A:
            raise ValueError("192.0.2.10")
        return Outcome.REFUSED, ""

    r = check(listed(A, B), raising)
    assert (r.state, r.reason, r.failed) == (
        Exposure.UNVERIFIED,
        "probe_error",
        ((A, Outcome.ERROR, "ValueError"),),
    )


@pytest.mark.td("X4")
def test_run_checks_own_failure_is_check_failed_and_logs_the_type_only(capsys):
    clock = Clock(1000.0)
    calls = 0

    def failing_clock() -> float:  # fails once, when the probes have ended
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ZeroDivisionError
        return clock()

    r = check(listed(A), table_probe({A: Outcome.CONNECTED}), clock=failing_clock)
    assert (r.state, r.reason, r.probed, r.exposed, r.error) == (
        Exposure.UNVERIFIED,
        "check_failed",
        0,
        (),
        "ZeroDivisionError",
    )
    assert (r.started_at, r.finished_at, calls) == (1000.0, 1000.0, 3)

    monitor = monitor_of([r, RuntimeError("192.0.2.10 broke")], clock)
    anyio.run(monitor.first_check)
    anyio.run(monitor.first_check)  # the check callable itself raises
    assert monitor.result is not None
    assert (monitor.result.reason, monitor.result.error) == ("check_failed", "RuntimeError")
    assert (monitor.result.started_at, monitor.result.finished_at) == (1000.0, 1000.0)
    first, second = lines(capsys)
    for line, error in ((first, "ZeroDivisionError"), (second, "RuntimeError")):
        assert (line["level"], line["reason"], line["error"]) == ("ERROR", "check_failed", error)
        assert (line["exposed"], line["failed"]) == ([], [])
        assert "192.0.2.10" not in json.dumps(line)


@pytest.mark.td("X4")
@pytest.mark.parametrize("took", [0.0, 10.0])
def test_a_pass_goes_stale_from_its_checks_start(took):
    clock = Clock(1000.0)
    r = result(Exposure.LOCAL_ONLY, 1000.0, took=took)
    assert r.finished_at == 1000.0 + took  # the 10 s check ends at 1010
    monitor = monitor_of([r], clock, took=took)
    anyio.run(monitor.first_check)
    assert monitor.stale_after_s == 300 + check_bound_s(5.0) == 316
    clock.now = 1316.0
    assert monitor.current() is Exposure.LOCAL_ONLY
    assert monitor.refusal() is None
    assert monitor.health_reason() is None
    clock.now = math.nextafter(1316.0, math.inf)
    assert monitor.current() is Exposure.UNVERIFIED
    assert monitor.refusal() == exposure.Refusal(
        ErrorCode.EXPOSURE_UNVERIFIED, UNVERIFIED_MESSAGE, 1
    )
    assert monitor.health_reason() == "exposure_unverified"


@pytest.mark.td("X4")
def test_the_probe_maps_each_connect_failure(monkeypatch):
    calls: list[tuple[int, object, float]] = []

    class FakeSocket:
        def __init__(self, family: int, kind: int, raises: BaseException | None) -> None:
            self.family, self.raises, self.timeout = family, raises, None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def settimeout(self, t: float) -> None:
            self.timeout = t

        def connect(self, target: object) -> None:
            calls.append((self.family, target, self.timeout))
            if self.raises is not None:
                raise self.raises

    def with_error(raises: BaseException | None):
        monkeypatch.setattr(
            exposure.socket, "socket", lambda f, k: FakeSocket(f, k, raises), raising=True
        )

    v6_address = Address(IPv6Address(LINK_LOCAL | 0x10), 4)
    cases = [
        (None, (Outcome.CONNECTED, "")),
        (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), (Outcome.REFUSED, "")),
        (TimeoutError("timed out"), (Outcome.TIMEOUT, "")),
        # The OS's own name: WSAEADDRNOTAVAIL on Windows.
        (
            OSError(errno.EADDRNOTAVAIL, "x"),
            (Outcome.ERROR, errno.errorcode[errno.EADDRNOTAVAIL]),
        ),
        (OSError(errno.ENETUNREACH, "x"), (Outcome.ERROR, errno.errorcode[errno.ENETUNREACH])),
        (OSError("no errno"), (Outcome.ERROR, "")),
        (OSError(999999, "unknown"), (Outcome.ERROR, "")),
    ]
    for raises, expected in cases:
        with_error(raises)
        assert probe(A, PORT, 2.5) == expected
        assert probe(v6_address, PORT, 2.5) == expected
    assert calls[:2] == [
        (socket.AF_INET, ("192.0.2.10", PORT), 2.5),
        (socket.AF_INET6, (str(IPv6Address(LINK_LOCAL | 0x10)), PORT, 0, 4), 2.5),
    ]
    assert errno_name(OSError(errno.EACCES, "x")) == "EACCES"


# --- The monitor's schedule, Retry-After and lines (X6 tests them again through the app) ------


def run_monitor(monitor: ExposureMonitor, clock: Clock, delays: list[float], checks: int) -> None:
    """`first_check`, then `run` until `checks` more checks have run."""

    class Stop(Exception):
        pass

    async def main() -> None:
        await monitor.first_check()
        with pytest.raises(Stop):
            await monitor.run()

    async def fake_sleep(d: float) -> None:
        if len(delays) == checks:
            raise Stop
        delays.append(d)
        clock.now += d

    monitor._sleep = fake_sleep
    anyio.run(main)


def scripted(clock: Clock, states: list[Exposure], took: float, starts: list[float]):
    it = iter(states)

    async def fake_check() -> CheckResult:
        start = clock.now
        starts.append(start)
        clock.now += took
        return result(next(it), start, took=took)

    return fake_check


def test_the_schedule_is_measured_from_each_checks_start(capsys):
    clock = Clock(1000.0)
    starts: list[float] = []
    states = [Exposure.LOCAL_ONLY, Exposure.UNVERIFIED, Exposure.EXPOSED, Exposure.LOCAL_ONLY]
    monitor = ExposureMonitor(
        scripted(clock, states, 10.0, starts),
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=5.0,
        clock=clock,
    )
    delays: list[float] = []
    run_monitor(monitor, clock, delays, 3)
    assert delays == [290.0, 20.0, 20.0]
    assert starts == [1000.0, 1300.0, 1330.0, 1360.0]


def test_a_check_that_outlasts_the_retry_is_followed_at_once():
    clock = Clock(1000.0)
    starts: list[float] = []
    states = [Exposure.UNVERIFIED, Exposure.UNVERIFIED, Exposure.LOCAL_ONLY]
    monitor = ExposureMonitor(
        scripted(clock, states, 45.0, starts),
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=5.0,
        clock=clock,
    )
    delays: list[float] = []
    run_monitor(monitor, clock, delays, 2)
    assert delays == [0.0, 0.0]
    assert starts == [1000.0, 1045.0, 1090.0]


def test_an_hour_of_passes_checks_every_interval_and_logs_once(capsys):
    clock = Clock(1000.0)
    starts: list[float] = []
    monitor = ExposureMonitor(
        scripted(clock, [Exposure.LOCAL_ONLY] * 13, 7.0, starts),
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=5.0,
        clock=clock,
    )
    delays: list[float] = []
    run_monitor(monitor, clock, delays, 12)
    assert [b - a for a, b in zip(starts, starts[1:], strict=False)] == [300.0] * 12
    [line] = lines(capsys)
    assert (line["level"], line["state"]) == ("INFO", "local_only")


def test_the_lines_follow_the_state(capsys):
    clock = Clock(1000.0)
    states = [
        Exposure.LOCAL_ONLY,
        Exposure.LOCAL_ONLY,
        Exposure.EXPOSED,
        Exposure.EXPOSED,
        Exposure.UNVERIFIED,
        Exposure.UNVERIFIED,
        Exposure.LOCAL_ONLY,
    ]
    monitor = ExposureMonitor(
        scripted(clock, states, 1.0, []),
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=5.0,
        clock=clock,
    )
    for _ in states:
        anyio.run(monitor.first_check)
    assert [(x["level"], x["state"]) for x in lines(capsys)] == [
        ("INFO", "local_only"),
        ("ERROR", "exposed"),
        ("ERROR", "exposed"),
        ("WARNING", "unverified"),
        ("WARNING", "unverified"),
        ("INFO", "local_only"),
    ]


def test_retry_after_is_the_probe_timeout_while_a_check_runs():
    clock = Clock(1000.0)
    seen: list[exposure.Refusal | None] = []
    monitor: ExposureMonitor

    async def slow_check() -> CheckResult:
        seen.append(monitor.refusal())
        return result(Exposure.UNVERIFIED, clock.now, reason="probe_timeout")

    monitor = ExposureMonitor(
        slow_check,
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=2.2,
        clock=clock,
        interval_s=600,
        retry_s=40,
    )
    assert monitor.current() is Exposure.UNVERIFIED
    assert monitor.refusal() == exposure.Refusal(
        ErrorCode.EXPOSURE_UNVERIFIED, UNVERIFIED_MESSAGE, 3
    )
    assert monitor.stale_after_s == 600 + check_bound_s(2.2)
    anyio.run(monitor.first_check)
    anyio.run(monitor.first_check)
    assert [s.retry_after for s in seen if s is not None] == [3, 3]
    assert monitor.refusal().retry_after == 40  # type: ignore[union-attr]
    clock.now += 39.5
    assert monitor.refusal().retry_after == 1  # type: ignore[union-attr]

    tiny = ExposureMonitor(
        slow_check, RequestLog("INFO", "node-a"), port=PORT, probe_timeout_s=0.2, clock=clock
    )
    assert tiny.refusal().retry_after == 1  # type: ignore[union-attr]


def test_run_starts_at_once_without_a_first_check():
    clock = Clock(1000.0)
    starts: list[float] = []
    monitor = ExposureMonitor(
        scripted(clock, [Exposure.LOCAL_ONLY] * 2, 1.0, starts),
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=5.0,
        clock=clock,
    )
    delays: list[float] = []

    class Stop(Exception):
        pass

    async def fake_sleep(d: float) -> None:
        if len(delays) == 2:
            raise Stop
        delays.append(d)
        clock.now += d

    monitor._sleep = fake_sleep

    async def main() -> None:
        with pytest.raises(Stop):
            await monitor.run()

    anyio.run(main)
    assert delays == [0.0, 299.0]
    assert starts == [1000.0, 1300.0]


def test_the_default_sleep_and_clock_are_anyios_and_monotonic():
    monitor = ExposureMonitor(
        lambda: None,  # type: ignore[arg-type, return-value]
        RequestLog("INFO", "node-a"),
        port=PORT,
        probe_timeout_s=5.0,
    )
    assert monitor._sleep is anyio.sleep
    assert monitor._clock is time.monotonic
    assert (monitor._interval_s, monitor._retry_s) == (300, 30)


# --- The test-mode fixture (X9 tests it again through a sidecar process) ----------------------


def test_the_fixture_replaces_the_listing_and_the_probes(tmp_path):
    path = tmp_path / "exposure.json"
    path.write_text(
        json.dumps(
            {
                "addresses": [
                    {"address": "192.0.2.10", "outcome": "refused"},
                    {"address": "198.51.100.7", "outcome": "connected"},
                    {"address": v6(LINK_LOCAL | 0x10), "scope_id": 3, "outcome": "connected"},
                ]
            }
        ),
        encoding="utf-8",
    )
    list_addresses, fixture_probe = fixture_source(path)
    assert fixture_probe(A, PORT, 1.0) == (Outcome.ERROR, "")  # nothing read yet
    t0 = time.perf_counter()
    r = check(list_addresses, fixture_probe)
    assert (r.state, r.probed, r.exposed) == (
        Exposure.EXPOSED,
        3,
        (Address(IPv4Address("198.51.100.7")), Address(IPv6Address(LINK_LOCAL | 0x10), 3)),
    )
    # Rewritten between two checks: the next check reads it again.
    entries = [
        {"address": "192.0.2.10", "outcome": "refused"},
        {"address": "192.0.2.11", "outcome": "timeout"},
        {"address": "192.0.2.12", "outcome": "error"},
    ]
    path.write_text(json.dumps({"addresses": entries}), encoding="utf-8")
    r = check(list_addresses, fixture_probe, timeout_s=30.0)
    assert (r.reason, r.failed) == (
        "probe_timeout",
        ((B, Outcome.TIMEOUT, ""), (C, Outcome.ERROR, "")),
    )
    assert time.perf_counter() - t0 < 2 * TIMING_BOUND_S + 0.5  # a fixture never sleeps
    path.write_text(json.dumps({"addresses": entries[:1]}), encoding="utf-8")
    assert check(list_addresses, fixture_probe).state is Exposure.LOCAL_ONLY
    # An address the fixture's last reading doesn't name is an error.
    assert fixture_probe(B, PORT, 1.0) == (Outcome.ERROR, "")


@pytest.mark.parametrize(
    "content",
    [
        pytest.param('{"listing": "error"}', id="listing-error"),
        pytest.param("{", id="not-json"),
        pytest.param(b"\xff\xfe".decode("latin-1"), id="not-utf8"),
        pytest.param("[]", id="not-an-object"),
        pytest.param('{"listing": "ok"}', id="listing-other"),
        pytest.param('{"addresses": [], "x": 1}', id="extra-key"),
        pytest.param('{"addresses": {}}', id="addresses-not-a-list"),
        pytest.param('{"addresses": [1]}', id="entry-not-an-object"),
        pytest.param('{"addresses": [{"address": "192.0.2.10"}]}', id="no-outcome"),
        pytest.param('{"addresses": [{"outcome": "refused"}]}', id="no-address"),
        pytest.param(
            '{"addresses": [{"address": "192.0.2.10", "outcome": "refused", "x": 1}]}',
            id="entry-extra-key",
        ),
        pytest.param(
            '{"addresses": [{"address": "192.0.2.10", "outcome": "maybe"}]}', id="bad-outcome"
        ),
        pytest.param('{"addresses": [{"address": "nope", "outcome": "refused"}]}', id="bad-ip"),
        pytest.param('{"addresses": [{"address": 1, "outcome": "refused"}]}', id="ip-not-str"),
        pytest.param(
            '{"addresses": [{"address": "192.0.2.10", "outcome": 1}]}', id="outcome-not-str"
        ),
        pytest.param(
            '{"addresses": [{"address": "192.0.2.10", "outcome": "refused", "scope_id": -1}]}',
            id="scope-negative",
        ),
        pytest.param(
            '{"addresses": [{"address": "192.0.2.10", "outcome": "refused", "scope_id": true}]}',
            id="scope-bool",
        ),
        pytest.param("[" * 100_000 + "]" * 100_000, id="too-deep"),  # #209
    ],
)
def test_a_bad_fixture_fails_the_listing(tmp_path, content):
    path = tmp_path / "exposure.json"
    path.write_bytes(content.encode("latin-1"))
    list_addresses, fixture_probe = fixture_source(path)
    with pytest.raises(ListingError):
        list_addresses()
    r = check(list_addresses, fixture_probe)
    assert (r.state, r.reason) == (Exposure.UNVERIFIED, "listing_failed")


def test_a_missing_or_empty_fixture_fails_the_listing(tmp_path):
    list_addresses, fixture_probe = fixture_source(tmp_path / "absent.json")
    assert check(list_addresses, fixture_probe).reason == "listing_failed"
    path = tmp_path / "empty.json"
    path.write_text('{"addresses": []}', encoding="utf-8")
    list_addresses, fixture_probe = fixture_source(path)
    assert list_addresses() == []
    assert check(list_addresses, fixture_probe).reason == "listing_failed"


# --- X8: the real address list and probe -------------------------------------------------------


def source_address() -> Address | None:
    """The address the OS would send from towards 192.0.2.1 (nothing is sent), or None when
    the runner has no route there."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
        except OSError:
            return None
        return Address(IPv4Address(s.getsockname()[0]))


@pytest.mark.td("X8")
def test_the_real_address_list():
    addresses = system_addresses()
    assert addresses
    assert not [a for a in addresses if a.ip.is_loopback]
    assert len(set(addresses)) == len(addresses)
    assert addresses == sorted(addresses, key=Address.sort_key)
    for a in addresses:
        if isinstance(a.ip, IPv6Address) and a.ip.is_link_local:
            assert a.scope_id > 0
            assert (int(a.ip) >> 96) & 0xFFFF == 0
        else:
            assert a.scope_id == 0
    source = source_address()
    if source is not None:
        assert source in addresses
    print(f"X8 {sys.platform}: {len(addresses)} addresses, source {source}")


def interfaces_of(failed) -> dict[str, str]:
    """Each failed address and the adapter `ifaddr` lists it on, for X8's finding (§8.1)."""
    import ifaddr

    names = {}
    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            text = ip.ip[0] if isinstance(ip.ip, tuple) else ip.ip
            names[str(text).split("%")[0]] = f"{adapter.nice_name} ({adapter.name})"
    return {str(a.ip): names.get(str(a.ip), "?") for a, _, _ in failed}


@pytest.mark.td("X8")
def test_the_real_check_tells_loopback_from_a_wildcard_bind():
    timeout_s = 5.0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as loop:
        loop.bind((LOOPBACK, 0))
        loop.listen()
        port = loop.getsockname()[1]
        assert probe(Address(IPv4Address(LOOPBACK)), port, timeout_s) == (Outcome.CONNECTED, "")
        t0 = time.perf_counter()
        r = anyio.run(
            partial(
                run_check,
                system_addresses,
                probe,
                port=port,
                timeout_s=timeout_s,
                clock=time.monotonic,
            )
        )
        elapsed = time.perf_counter() - t0
        # S4a-R18: only IPv6 link-local timeouts (a macOS runner's `utun`s) and, from #199,
        # their ENETDOWN errors (a Mac's down `nan0`) may be left over.
        note = f"X8 {sys.platform}: interfaces of the failed addresses: {interfaces_of(r.failed)}"
        assert (r.state, r.reason) == (Exposure.LOCAL_ONLY, "refused"), note
        assert all(
            (o is Outcome.TIMEOUT or (o is Outcome.ERROR and n in exposure.NET_DOWN))
            and a.ip.version == 6
            and a.ip.is_link_local
            for a, o, n in r.failed
        ), note
        if r.failed:
            print(note)
        rounds = math.ceil(r.probed / PROBE_THREADS)
        assert elapsed < timeout_s * rounds + TIMING_BOUND_S
        first = system_addresses()[0]
        t0 = time.perf_counter()
        assert probe(first, port, timeout_s) == (Outcome.REFUSED, "")
        print(
            f"X8 {sys.platform}: {r.probed} addresses refused in {elapsed:.3f} s; "
            f"one refused probe took {time.perf_counter() - t0:.3f} s"
        )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as wild:
        if sys.platform != "win32":
            wild.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        wild.bind(("0.0.0.0", port))  # nosec B104 # X8 binds the wildcard on purpose, briefly
        wild.listen(64)
        r = anyio.run(
            partial(
                run_check,
                system_addresses,
                probe,
                port=port,
                timeout_s=timeout_s,
                clock=time.monotonic,
            )
        )
    assert (r.state, r.reason) == (Exposure.EXPOSED, "connected")
    assert all(isinstance(a.ip, IPv4Address) for a in r.exposed)
    source = source_address()
    if source is not None:
        assert source in r.exposed
