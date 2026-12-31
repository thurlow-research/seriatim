"""The harness's own port helpers (#160): a server reserved after `closed_port()` must never
land on the port handed out as a dead upstream, or it answers for that upstream.

The OS decides which ephemeral port a bind of port 0 gets, so these tests script it: a fake
socket class hands out ports from a list, and the tests check which port each helper keeps
and that every port it skipped was closed again.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import types
from collections.abc import Callable
from pathlib import Path

import harness
import pytest


class FakeSocket:
    """Stands in for `socket.socket`: each bind of port 0 takes the next scripted port."""

    script: list[int] = []
    made: list[FakeSocket] = []

    def __init__(self, *args: object) -> None:
        self.port: int | None = None
        self.closed = False
        FakeSocket.made.append(self)

    def bind(self, addr: tuple[str, int]) -> None:
        assert addr == (harness.LOOPBACK, 0)
        self.port = FakeSocket.script.pop(0)

    def getsockname(self) -> tuple[str, int]:
        assert self.port is not None
        return (harness.LOOPBACK, self.port)

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeSocket:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class FakeClaim:
    def close(self) -> None:
        pass


@pytest.fixture
def ports(monkeypatch):
    """Script the ports the OS hands out, with an empty handed-out set. Only the harness's own
    `socket` name is replaced, so no other thread's sockets are touched."""
    FakeSocket.made = []
    monkeypatch.setattr(harness, "_HANDED_OUT", set())
    monkeypatch.setattr(harness, "_CLAIMS", [])  # quality-ok: fake claim #461
    monkeypatch.setattr(harness, "_claim", lambda port: FakeClaim())  # quality-ok: fake claim #461
    fake = types.SimpleNamespace(
        socket=FakeSocket, AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM
    )
    monkeypatch.setattr(harness, "socket", fake)

    def script(*seq: int) -> None:
        FakeSocket.script = list(seq)

    return script


def test_reserve_socket_skips_a_port_closed_port_handed_out(ports):
    ports(5000, 5000, 5001)
    assert harness.closed_port() == 5000
    sock = harness.reserve_socket()
    assert sock.getsockname()[1] == 5001
    assert not sock.closed
    # Both sockets that got 5000 are closed: closed_port's, and the one reserve_socket skipped.
    assert [s.closed for s in FakeSocket.made] == [True, True, False]


def test_reserve_socket_takes_any_port_when_none_was_handed_out(ports):
    ports(5000)
    assert harness.reserve_socket().getsockname()[1] == 5000


def test_closed_port_never_returns_a_port_twice(ports):
    ports(5000, 5000, 5002)
    assert harness.closed_port() == 5000
    assert harness.closed_port() == 5002
    assert harness._HANDED_OUT == {5000, 5002}
    assert all(s.closed for s in FakeSocket.made)


def test_a_skipped_port_is_closed_before_the_next_bind(ports, monkeypatch):
    """A skipped socket is never held: bound but not listening, a dead upstream's port would
    drop a SYN on macOS instead of refusing it."""
    ports(5000, 5000, 5000, 5003)
    harness._HANDED_OUT.add(5000)
    open_before_bind: list[int] = []
    real_bind = FakeSocket.bind

    def bind(self, addr):
        open_before_bind.append(sum(not s.closed for s in FakeSocket.made))
        real_bind(self, addr)

    monkeypatch.setattr(FakeSocket, "bind", bind)
    assert harness.reserve_socket().getsockname()[1] == 5003
    # Only the socket being bound is open at each bind.
    assert open_before_bind == [1, 1, 1, 1]
    assert [s.closed for s in FakeSocket.made] == [True, True, True, False]


def test_reserve_socket_gives_up_after_its_tries(ports):
    ports(*([5000] * harness._PORT_TRIES))
    harness._HANDED_OUT.add(5000)
    with pytest.raises(RuntimeError, match="no fresh loopback port"):
        harness.reserve_socket()
    assert len(FakeSocket.made) == harness._PORT_TRIES
    assert all(s.closed for s in FakeSocket.made)


@pytest.mark.parametrize("method", ["bind", "getsockname"])
@pytest.mark.parametrize("helper", ["reserve_socket", "closed_port"])
def test_a_failed_bind_closes_its_socket(ports, monkeypatch, helper, method):
    """A bind (or getsockname) error propagates, and the socket it was made on is closed at
    once rather than left for the garbage collector (a retained traceback keeps it alive)."""
    ports(5000)

    def fail(self, *args):
        raise OSError(f"{method} failed")

    monkeypatch.setattr(FakeSocket, method, fail)
    with pytest.raises(OSError, match=f"{method} failed"):
        getattr(harness, helper)()
    assert len(FakeSocket.made) == 1
    assert FakeSocket.made[0].closed
    assert harness._HANDED_OUT == set()


def test_a_port_claimed_elsewhere_is_skipped(
    ports: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    ports(5000, 5001)
    taken = lambda port: None if port == 5000 else FakeClaim()  # noqa: E731
    monkeypatch.setattr(harness, "_claim", taken)  # quality-ok: fake claim #461
    assert harness.reserve_socket().getsockname()[1] == 5001
    assert [s.closed for s in FakeSocket.made] == [True, False]


def test_a_long_run_of_unclaimable_ports_is_walked_past(
    ports: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows reserves adjacent blocks of 100 UDP ports, which no process can claim."""
    ports(*range(5000, 5301))
    reserved = lambda port: None if port < 5300 else FakeClaim()  # noqa: E731
    monkeypatch.setattr(harness, "_claim", reserved)  # quality-ok: fake claim #461
    assert harness.closed_port() == 5300


# Run in a second interpreter: its first TCP bind of port 0 is steered onto the given port, as
# if the OS had handed that port out again, and it prints the port the helper then returns.
_OTHER_PROCESS = """
import socket, sys, types
import harness

target, helper = int(sys.argv[1]), sys.argv[2]
steered = []

class Steered(socket.socket):
    def bind(self, addr):
        if self.type == socket.SOCK_STREAM and not steered:
            steered.append(True)
            addr = (addr[0], target)
        super().bind(addr)

harness.socket = types.SimpleNamespace(
    socket=Steered,
    AF_INET=socket.AF_INET,
    SOCK_STREAM=socket.SOCK_STREAM,
    SOCK_DGRAM=socket.SOCK_DGRAM,
)
got = getattr(harness, helper)()
print(bool(steered), got if helper == "closed_port" else got.getsockname()[1])
"""


@pytest.mark.parametrize("helper", ["reserve_socket", "closed_port"])
def test_another_process_never_takes_a_closed_port(helper: str) -> None:
    port = harness.closed_port()
    done = subprocess.run(
        [sys.executable, "-c", _OTHER_PROCESS, str(port), helper],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    steered, got = done.stdout.split()
    assert steered == "True"
    assert int(got) != port


def test_the_real_helpers_never_collide():
    """A smoke test of the real sockets: many `closed_port()` calls, then as many
    reservations, and no reserved port is one that was handed out. Without the fix it fails
    only by chance; the scripted tests above are the guard."""
    handed = {harness.closed_port() for _ in range(32)}
    socks = [harness.reserve_socket() for _ in range(32)]
    try:
        assert handed.isdisjoint(s.getsockname()[1] for s in socks)
    finally:
        for s in socks:
            s.close()
