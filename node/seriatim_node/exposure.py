"""The exposure check: is Ollama reachable from the network? (TD-slice-4a §2.1; SPEC REQ-19.)

The check connects from the node to Ollama's port on each of the node's own non-loopback
addresses. Ollama bound to loopback refuses every one; Ollama bound to a wildcard or a LAN
address accepts at least one. It is a detector, not the boundary (REQ-19, "Limits of the
check"): a bind on another port, a firewall that filters the node's own connections, and
forwarding done elsewhere are outside it.

- `system_addresses`: the address list, from `ifaddr` (ADR-001 D7), which reads the OS's own
  `getifaddrs` or `GetAdaptersAddresses`, so this module has no OS branch;
- `probe`: one TCP connect, closed at once, nothing sent;
- `run_check`: the listing and the probes, each bounded, combined into one `CheckResult`.
  It never raises, and returns within `check_bound_s(timeout_s)`;
- `ExposureMonitor`: the result in force, its staleness, the refusal and health's reason,
  and the schedule (every 300 s from each check's start after a pass, 30 s after anything
  else);
- `fixture_source`: test mode's replacement for the listing and the probes (Q14).

S4a-1 added the module; S4a-3 wired it into `app.py`, which runs the monitor in every sidecar.
"""
# CI: a push to main that changes this file mutates all of it (SPEC REQ-61; TD-slice-1 Appendix B).

from __future__ import annotations

import asyncio
import errno
import json
import math
import socket
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import ifaddr

from seriatim_node.app import ErrorCode, RequestLog


class Exposure(StrEnum):
    """The contract's `NodeStatus.ollama.exposure`."""

    LOCAL_ONLY = "local_only"
    EXPOSED = "exposed"
    UNVERIFIED = "unverified"


class Outcome(StrEnum):
    """How one probe ended."""

    REFUSED = "refused"
    CONNECTED = "connected"
    TIMEOUT = "timeout"
    ERROR = "error"


@dataclass(frozen=True)
class Address:
    """One address to probe. `scope_id` is the interface index, set for IPv6 link-local only."""

    ip: IPv4Address | IPv6Address
    scope_id: int = 0

    def __str__(self) -> str:
        if self.scope_id:
            return f"{self.ip}%{self.scope_id}"
        return str(self.ip)

    def sort_key(self) -> tuple[int, int, int]:
        return (self.ip.version, int(self.ip), self.scope_id)


class ListingError(Exception):
    """The addresses could not be listed. The message is fixed text, with no address in it."""


Probe = Callable[[Address, int, float], tuple[Outcome, str]]
Failure = tuple[Address, Outcome, str]


@dataclass(frozen=True)
class CheckResult:
    state: Exposure
    reason: str  # a fixed word: §2.1, "Combining the outcomes"
    probed: int  # how many addresses were probed
    exposed: tuple[Address, ...]  # the addresses that accepted
    failed: tuple[Failure, ...]  # timeouts and errors, with the errno name
    started_at: float  # the monitor's monotonic clock, when the check began
    finished_at: float
    error: str | None = None  # `check_failed` only: the exception's type name, nothing more


# --- The address list --------------------------------------------------------------------------

_GROUP_SHIFT = 96  # the second 16-bit group of an IPv6 address: bits 96 to 111
_GROUP_MASK = 0xFFFF << _GROUP_SHIFT


def _parse_entry(raw: object) -> Address:
    """One `ifaddr.IP.ip`: a string for IPv4, `(address, flowinfo, scope_id)` for IPv6."""
    if isinstance(raw, str):
        return Address(IPv4Address(raw))
    if not (
        isinstance(raw, tuple)
        and len(raw) == 3
        and isinstance(raw[0], str)
        and type(raw[2]) is int
        and raw[2] >= 0
    ):
        raise ListingError("an interface address could not be parsed")
    ip = IPv6Address(raw[0])
    if ip.scope_id is not None:
        raise ListingError("an interface address could not be parsed")
    if not ip.is_link_local:
        return Address(ip)  # the scope id is used for link-local addresses only
    scope_id: int = raw[2]
    group = (int(ip) & _GROUP_MASK) >> _GROUP_SHIFT
    if group:  # the KAME form: the interface index embedded in the second group
        if scope_id and scope_id != group:
            raise ListingError("a link-local address has two different interface indices")
        scope_id = group
        ip = IPv6Address(int(ip) & ~_GROUP_MASK)
    if not scope_id:
        raise ListingError("a link-local address has no interface index")
    return Address(ip, scope_id)


def addresses_of(adapters: Iterable[Any]) -> list[Address]:
    """The addresses to probe, from `ifaddr` adapters (§2.1, "The address list"): loopback
    dropped, link-local scope ids set, duplicates once, in numeric order.

    Raises `ListingError` for an entry it can't parse, a link-local address without a usable
    scope id, and an empty list (Q6).
    """
    found: set[Address] = set()
    try:
        for adapter in adapters:
            for entry in adapter.ips:
                address = _parse_entry(entry.ip)
                if not address.ip.is_loopback:
                    found.add(address)
    except ListingError:
        raise
    except Exception as e:  # a value ifaddr should never give: unparseable, so fail closed
        raise ListingError("an interface address could not be parsed") from e
    if not found:
        raise ListingError("no non-loopback address")
    return sorted(found, key=Address.sort_key)


def system_addresses() -> list[Address]:
    """Every non-loopback address of every interface (§2.1). Raises `ListingError`."""
    try:
        adapters = ifaddr.get_adapters()
    except Exception as e:
        raise ListingError("the interfaces could not be listed") from e
    return addresses_of(adapters)


# --- The probe ---------------------------------------------------------------------------------


def errno_name(e: OSError) -> str:
    """The errno's symbolic name (`EADDRNOTAVAIL`, `WSAEACCES`, ...), or `""`."""
    if isinstance(e.errno, int):
        return errno.errorcode.get(e.errno, "")
    return ""


def probe(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
    """One blocking TCP connect to `address` and `port`, closed at once (§2.1, "The probe")."""
    target: tuple[str, int] | tuple[str, int, int, int]
    if isinstance(address.ip, IPv4Address):
        family, target = socket.AF_INET, (str(address.ip), port)
    else:
        family, target = socket.AF_INET6, (str(address.ip), port, 0, address.scope_id)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(target)
    except ConnectionRefusedError:
        return Outcome.REFUSED, ""
    except TimeoutError:
        return Outcome.TIMEOUT, ""
    except OSError as e:
        return Outcome.ERROR, errno_name(e)
    return Outcome.CONNECTED, ""


# --- The check ---------------------------------------------------------------------------------

PROBE_THREADS = 32  # the check's own limiter, so probes never take the shared thread pool


NOT_STARTED = "not_started"  # a leftover address's mark in `failed`: its probe never began

# The probe's errno names for "the interface is down" (#199): `ENETDOWN`, and Windows' name
# for the same code, which `errno.errorcode` may give there.
NET_DOWN = frozenset({"ENETDOWN", "WSAENETDOWN"})


def probes_bound_s(timeout_s: float) -> float:
    """How long the probes may run, all together (§2.1, "The probes' bound")."""
    return 2 * timeout_s + 1


def check_bound_s(timeout_s: float) -> float:
    """How long a whole check may run: the listing's deadline plus the probes'."""
    return timeout_s + probes_bound_s(timeout_s)


def combine(
    outcomes: list[tuple[Address, Outcome, str]], started_at: float, finished_at: float
) -> CheckResult:
    """The result of a listed check (§2.1, "Combining the outcomes"); the first rule wins."""
    exposed = tuple(a for a, o, _ in outcomes if o is Outcome.CONNECTED)
    failed = tuple((a, o, n) for a, o, n in outcomes if o in (Outcome.TIMEOUT, Outcome.ERROR))
    kinds = {o for _, o, _ in outcomes}
    # S4a-R18 (Q18): an IPv6 link-local TIMEOUT (a macOS `utun` address, say) doesn't make
    # the check uncertain once another address has answered definitely. It stays in `failed`.
    # An address that was never probed (`NOT_STARTED`) always counts (§2.1, step 3).
    # #199 extends it to `ENETDOWN` on an IPv6 link-local address: the interface is down (a
    # Mac's `nan0`), so nothing can reach that address until it comes back up. Every other
    # error, and `ENETDOWN` anywhere else, still counts.
    definite = bool(kinds & {Outcome.REFUSED, Outcome.CONNECTED})

    def discounted(a: Address) -> bool:
        return definite and a.ip.version == 6 and a.ip.is_link_local

    timeouts = [
        a
        for a, o, n in outcomes
        if o is Outcome.TIMEOUT and not (n != NOT_STARTED and discounted(a))
    ]
    errors = [
        a for a, o, n in outcomes if o is Outcome.ERROR and not (n in NET_DOWN and discounted(a))
    ]
    if exposed:
        state, reason = Exposure.EXPOSED, "connected"
    elif timeouts:
        state, reason = Exposure.UNVERIFIED, "probe_timeout"
    elif errors:
        state, reason = Exposure.UNVERIFIED, "probe_error"
    else:
        state, reason = Exposure.LOCAL_ONLY, "refused"
    return CheckResult(state, reason, len(outcomes), exposed, failed, started_at, finished_at)


def _unverified(reason: str, started_at: float, finished_at: float, **kw: Any) -> CheckResult:
    return CheckResult(Exposure.UNVERIFIED, reason, 0, (), (), started_at, finished_at, **kw)


# The listings whose thread still runs (#159), so a hung one is never started twice.
_LISTING: set[Callable[[], list[Address]]] = set()
_LISTING_LOCK = threading.Lock()


async def _list_in_daemon(list_addresses: Callable[[], list[Address]]) -> list[Address] | None:
    """`list_addresses()` in a daemon thread of its own, so a listing that never returns can't
    hold up the interpreter's exit, as an abandoned anyio worker thread would (#159). While an
    earlier call of the same listing still runs, raises `ListingError` at once rather than
    starting another thread: a hung listing costs one thread, not one per retry. The thread
    hands its result back through an event and never waits for the loop to take it (#164):
    if the caller has gone, nothing waits for it.

    The sidecar runs on asyncio (uvicorn), so the hand-back is `call_soon_threadsafe` on the
    running loop. It never blocks: anyio's `from_thread.run_sync` would wait for the loop to
    run the call, and a loop that has stopped but isn't yet closed never does, so the thread
    would hang there for ever. On a stopped loop the call is queued and dropped when the loop
    closes; on a closed loop it raises `RuntimeError`, and the result is dropped."""
    # Both before the entry is added (#164): if either raised, nothing would clear it.
    loop = asyncio.get_running_loop()
    done = anyio.Event()
    with _LISTING_LOCK:
        if list_addresses in _LISTING:
            raise ListingError("an earlier listing is still running")
        _LISTING.add(list_addresses)
    box: list[list[Address] | Exception] = []

    def work() -> None:
        try:
            box.append(list_addresses())
        except Exception as e:
            box.append(e)
        finally:
            with _LISTING_LOCK:
                _LISTING.discard(list_addresses)
            try:  # queued, never awaited: a stopped loop would never run it (#164)
                loop.call_soon_threadsafe(done.set)
            except RuntimeError:  # the event loop has closed: the check ended long ago
                pass

    try:
        threading.Thread(target=work, name="seriatim-exposure-listing", daemon=True).start()
    except BaseException:  # no thread, so nothing else would ever clear the entry
        with _LISTING_LOCK:
            _LISTING.discard(list_addresses)
        raise
    await done.wait()
    if not box:  # the listing raised a BaseException, which its thread reports
        return None
    if isinstance(box[0], Exception):
        raise box[0]
    return box[0]


async def _list(list_addresses: Callable[[], list[Address]], timeout_s: float) -> list[Address]:
    """The listing, in an abandonable daemon thread, within `timeout_s`. Raises
    `ListingError`."""
    addresses: list[Address] | None = None
    with anyio.move_on_after(timeout_s):
        try:
            addresses = await _list_in_daemon(list_addresses)
        except Exception as e:
            raise ListingError("the addresses could not be listed") from e
    if not addresses:  # the deadline passed, or the list is empty (Q6)
        raise ListingError("no address listed in time")
    return addresses


async def _probe_all(
    addresses: list[Address], probe: Probe, port: int, timeout_s: float
) -> list[tuple[Address, Outcome, str]]:
    """Every probe at once, at most `PROBE_THREADS` running; a probe still running at the
    probes' deadline counts as `TIMEOUT`, and one that raises as `ERROR` with its type. An
    address whose probe never got a thread is a `TIMEOUT` marked `NOT_STARTED`, which
    S4a-R18 never discounts."""
    limiter = anyio.CapacityLimiter(PROBE_THREADS)
    done: dict[int, tuple[Outcome, str]] = {}
    started: set[int] = set()

    def run(i: int, address: Address) -> tuple[Outcome, str]:
        started.add(i)  # in the probe's own thread, once the limiter has let it in
        return probe(address, port, timeout_s)

    async def one(i: int, address: Address) -> None:
        try:
            done[i] = await anyio.to_thread.run_sync(
                run, i, address, abandon_on_cancel=True, limiter=limiter
            )
        except Exception as e:
            done[i] = (Outcome.ERROR, type(e).__name__)

    with anyio.move_on_after(probes_bound_s(timeout_s)):
        async with anyio.create_task_group() as tg:
            for i, address in enumerate(addresses):
                tg.start_soon(one, i, address)
    return [
        (a, *done.get(i, (Outcome.TIMEOUT, "" if i in started else NOT_STARTED)))
        for i, a in enumerate(addresses)
    ]


async def run_check(
    list_addresses: Callable[[], list[Address]],
    probe: Probe,
    *,
    port: int,
    timeout_s: float,
    clock: Callable[[], float],
) -> CheckResult:
    """One check (§2.1, "The check"). Never raises; returns within `check_bound_s(timeout_s)`."""
    started_at = clock()
    try:
        try:
            addresses = await _list(list_addresses, timeout_s)
        except ListingError:
            return _unverified("listing_failed", started_at, clock())
        outcomes = await _probe_all(addresses, probe, port, timeout_s)
        return combine(outcomes, started_at, clock())
    except Exception as e:
        return _unverified("check_failed", started_at, clock(), error=type(e).__name__)


# --- The monitor -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Refusal:
    """What the proxy answers a gated request with (TD-slice-4a §2.4)."""

    code: ErrorCode
    message: str
    retry_after: int | None


EXPOSED_MESSAGE = "Ollama is reachable from the network on this node"
UNVERIFIED_MESSAGE = "the node has not verified that Ollama is unreachable from the network"
_HEALTH_REASONS = {Exposure.EXPOSED: "ollama_exposed", Exposure.UNVERIFIED: "exposure_unverified"}


class ExposureMonitor:
    """The exposure result in force, and the loop that renews it (§2.1, "The monitor").

    The state is one `CheckResult`, replaced in one assignment on the event loop after the
    check's last await, so `refusal()`, which never awaits, sees the old result or the new.
    """

    def __init__(
        self,
        check: Callable[[], Awaitable[CheckResult]],
        log: RequestLog,
        *,
        port: int,
        probe_timeout_s: float,
        interval_s: float = 300,
        retry_s: float = 30,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    ) -> None:
        self._check = check
        self._log = log
        self._port = port
        self._probe_timeout_s = probe_timeout_s
        self._interval_s = interval_s
        self._retry_s = retry_s
        self._clock = clock
        self._sleep = sleep
        self._result: CheckResult | None = None
        self._running = False
        # A pass is never trusted longer than this after its check started.
        self.stale_after_s = interval_s + check_bound_s(probe_timeout_s)

    @property
    def result(self) -> CheckResult | None:
        return self._result

    async def first_check(self) -> None:
        """One check, before the listener opens (Q2)."""
        await self._one_check()

    async def run(self) -> None:
        """Check for ever, each check starting `interval_s` after the last one started when it
        passed, `retry_s` after when it didn't (Q3). Returns only when cancelled."""
        while True:
            await self._sleep(max(0.0, self._next_due() - self._clock()))
            await self._one_check()

    def current(self) -> Exposure:
        """The state in force: `UNVERIFIED` before the first check and once stale."""
        r = self._result
        if r is None or self._clock() - r.started_at > self.stale_after_s:
            return Exposure.UNVERIFIED
        return r.state

    def refusal(self) -> Refusal | None:
        """The refusal for a gated request, or None. Synchronous: never awaits."""
        state = self.current()
        if state is Exposure.LOCAL_ONLY:
            return None
        if state is Exposure.EXPOSED:
            return Refusal(ErrorCode.OLLAMA_EXPOSED, EXPOSED_MESSAGE, None)
        return Refusal(ErrorCode.EXPOSURE_UNVERIFIED, UNVERIFIED_MESSAGE, self._retry_after())

    def health_reason(self) -> str | None:
        """`ollama_exposed`, `exposure_unverified` or None (REQ-18)."""
        return _HEALTH_REASONS.get(self.current())

    def _next_due(self) -> float:
        r = self._result
        if r is None:
            return self._clock()
        wait = self._interval_s if r.state is Exposure.LOCAL_ONLY else self._retry_s
        return r.started_at + wait

    def _retry_after(self) -> int:
        """Q8: whole seconds until the next check is due, at least 1; the probe timeout
        rounded up while a check is running or before the first has a result."""
        if self._running or self._result is None:
            return max(1, math.ceil(self._probe_timeout_s))
        return max(1, math.ceil(self._next_due() - self._clock()))

    async def _one_check(self) -> None:
        started_at = self._clock()
        self._running = True
        try:
            result = await self._check()
        except Exception as e:
            result = _unverified("check_failed", started_at, self._clock(), error=type(e).__name__)
        finally:
            self._running = False
        previous, self._result = self._result, result
        self._write(result, previous)

    def _write(self, r: CheckResult, previous: CheckResult | None) -> None:
        """The `exposure` line (Q10): addresses go to this local log only."""
        if r.state is Exposure.LOCAL_ONLY:
            if previous is not None and previous.state is Exposure.LOCAL_ONLY:
                return  # an unchanged pass writes nothing
            level = "INFO"
        elif r.state is Exposure.EXPOSED or r.error is not None:
            level = "ERROR"
        else:
            level = "WARNING"
        fields: dict[str, object] = {
            "state": r.state.value,
            "reason": r.reason,
            "port": self._port,
            "probed": r.probed,
            "exposed": [str(a) for a in r.exposed],
            "failed": [{"address": str(a), "outcome": o.value, "errno": n} for a, o, n in r.failed],
        }
        if r.error is not None:
            fields["error"] = r.error
        self._log.event("exposure", level=level, **fields)


# --- The test-mode fixture (Q14) ---------------------------------------------------------------

_ENTRY_KEYS = frozenset({"address", "scope_id", "outcome"})


def _fixture_entry(entry: object) -> tuple[Address, Outcome]:
    """One entry; a `ValueError` for anything malformed, which `read_fixture` reports."""
    # address and outcome, an optional scope_id, and nothing else
    if not isinstance(entry, dict) or not {"address", "outcome"} <= set(entry) <= _ENTRY_KEYS:
        raise ValueError
    scope_id = entry.get("scope_id", 0)
    if type(scope_id) is not int or scope_id < 0:  # a whole number, never a bool
        raise ValueError
    if not isinstance(entry["address"], str) or not isinstance(entry["outcome"], str):
        raise ValueError
    return Address(ip_address(entry["address"]), scope_id), Outcome(entry["outcome"])


def read_fixture(path: Path) -> dict[Address, Outcome]:
    """The fixture's addresses and outcomes, in its order. Raises `ListingError` for
    `{"listing": "error"}` and for a file it can't read or parse, so a bad file fails closed."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data == {"listing": "error"}:
            raise ListingError("the fixture fails the listing")
        if not isinstance(data, dict) or set(data) != {"addresses"}:
            raise ValueError  # an object with addresses only
        if not isinstance(data["addresses"], list):
            raise ValueError
        return dict(_fixture_entry(e) for e in data["addresses"])
    # json.JSONDecodeError and UnicodeError are ValueErrors; RecursionError: nested too deep (#209)
    except (OSError, ValueError, RecursionError) as e:
        raise ListingError("the exposure fixture could not be read") from e


def fixture_source(path: Path) -> tuple[Callable[[], list[Address]], Probe]:
    """A listing and a probe that read `path` (§2.1, "The test-mode fixture"). The file is read
    at each listing, so the next check sees an edit; the probe answers from that reading at
    once, and never sleeps, `timeout` included."""
    table: dict[Address, Outcome] = {}

    def list_addresses() -> list[Address]:
        nonlocal table
        table = read_fixture(path)
        return list(table)

    def fixture_probe(address: Address, port: int, timeout_s: float) -> tuple[Outcome, str]:
        return table.get(address, Outcome.ERROR), ""

    return list_addresses, fixture_probe
