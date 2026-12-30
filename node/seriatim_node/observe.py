"""When a request's result is counted (TD-slice-4d §2.3, "Commit order").

A `Record` follows one request. The dispatcher closes it, and its result is then committed
exactly once: at once if a failure has been seen, else when the last parse of its answer
ends. A parse runs in a worker thread that nothing cancels. Used on the event loop only.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import TypeVar

from seriatim_node.metrics import Registry

# The log outcomes that are failures (§2.3).
FAILED_OUTCOMES = frozenset(
    {"internal_error", "upstream_unavailable", "upstream_error", "hold_exceeded", "saturated"}
)
_T = TypeVar("_T")


class Results:
    """The records closed and not yet counted."""

    def __init__(self, metrics: Registry) -> None:
        self.metrics = metrics
        self.waiting: set[Record] = set()

    def flush(self) -> None:
        """At shutdown: every waiting result, from the evidence so far."""
        for record in list(self.waiting):
            record.settle(final=True)


class Record:
    """What one request's counting needs."""

    def __init__(self, results: Results) -> None:
        self._results = results
        self.kind = "unclassified"
        self.name: str | None = None  # the parsed body's `model`
        self.model = "other"  # the label, once the proxy has picked one
        self.failed = False
        self.unknown = False  # the answer's end could not be checked
        self.countable = False  # sent, answered in full, and not a 4xx
        self.parses = 0
        self._closed = False
        self._counted = False

    def parse(
        self, work: Callable[[], _T], done: Callable[[_T | None], None]
    ) -> asyncio.Future[_T | None]:
        """`work` in a worker thread, then `done` with its result, or None if it raised or
        could not be started: a parse is telemetry, so it never raises into the relay. The
        future returned ends only after `done`, so whoever awaits it sees what `done` noted."""
        loop = asyncio.get_running_loop()
        noted: asyncio.Future[_T | None] = loop.create_future()
        # A submit that can't start a thread raises with its item already queued, where an
        # idle worker can take it first. So `run` takes `work` only once the submit has
        # returned or raised, and after a raise the cell is empty: the budget can go back.
        cell = [work]
        handed = threading.Event()

        def run() -> _T | None:
            handed.wait()
            return cell.pop()() if cell else None

        try:
            future = loop.run_in_executor(None, run)
        except Exception:
            cell.clear()
            self.unknown = True
            done(None)
            noted.set_result(None)
            return noted
        finally:
            handed.set()
        self.parses += 1

        def ended(f: asyncio.Future[_T | None]) -> None:
            self.parses -= 1
            result = None
            if f.cancelled() or f.exception() is not None:
                self.unknown = True
            else:
                result = f.result()
            done(result)
            self.settle()
            if not noted.done():
                noted.set_result(result)

        future.add_done_callback(ended)
        return noted

    def close(self) -> None:
        """The request has ended."""
        self._closed = True
        self._results.waiting.add(self)
        self.settle()

    def settle(self, *, final: bool = False) -> None:
        """Count the result, once, if it can be told by now."""
        if not self._closed or self._counted:
            return
        if not self.failed and self.parses and not final:
            return
        self._counted = True
        self._results.waiting.discard(self)
        if self.kind not in ("gated", "ungated") or not (self.failed or self.countable):
            return
        result = "failed" if self.failed else "unknown" if self.unknown or self.parses else "ok"
        self._results.metrics.inc("request_results_total", kind=self.kind, result=result)
