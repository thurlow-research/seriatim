"""The harness's own port helpers (#160): a server reserved after `closed_port()` must never
land on the port handed out as a dead upstream, or it answers for that upstream.

The OS decides which ephemeral port a bind of port 0 gets, so these tests script it: a fake
socket class hands out ports from a list, and the tests check which port each helper keeps
and that every port it skipped was closed again.
"""

from __future__ import annotations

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


@pytest.fixture
def ports(monkeypatch):
    """Script the ports the OS hands out, with an empty handed-out set."""
    FakeSocket.made = []
    monkeypatch.setattr(harness, "_HANDED_OUT", set())
    monkeypatch.setattr(harness.socket, "socket", FakeSocket)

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


def test_skipped_ports_stay_bound_until_a_fresh_one_is_found(ports):
    """A skipped socket is held while the search goes on, so the OS can't offer its port again
    within the call; it is closed only once the call returns."""
    ports(5000, 5000, 5000, 5003)
    harness._HANDED_OUT.add(5000)
    seen_open: list[bool] = []
    real_bind = FakeSocket.bind

    def bind(self, addr):
        seen_open.append(all(not s.closed for s in FakeSocket.made))
        real_bind(self, addr)

    FakeSocket.bind = bind  # type: ignore[method-assign]
    try:
        assert harness.reserve_socket().getsockname()[1] == 5003
    finally:
        FakeSocket.bind = real_bind  # type: ignore[method-assign]
    assert seen_open == [True, True, True, True]
    assert [s.closed for s in FakeSocket.made] == [True, True, True, False]


def test_reserve_socket_gives_up_after_its_tries(ports):
    ports(*([5000] * harness._PORT_TRIES))
    harness._HANDED_OUT.add(5000)
    with pytest.raises(RuntimeError, match="no fresh loopback port"):
        harness.reserve_socket()
    assert len(FakeSocket.made) == harness._PORT_TRIES
    assert all(s.closed for s in FakeSocket.made)


def test_the_real_helpers_never_collide():
    """Unscripted: many `closed_port()` calls, then as many reservations; no reserved port is
    one that was handed out."""
    handed = {harness.closed_port() for _ in range(32)}
    socks = [harness.reserve_socket() for _ in range(32)]
    try:
        assert handed.isdisjoint(s.getsockname()[1] for s in socks)
    finally:
        for s in socks:
            s.close()
