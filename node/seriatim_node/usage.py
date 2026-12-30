"""What the metrics read from Ollama's answer as it passes (TD-slice-4d §2.3, §2.5).

A `Tail` is fed a copy of each chunk. It keeps only the last two non-empty lines (in an event
stream, the last two `data:` lines), checks each
completed line for an in-stream error, and `read` then says whether the answer ended with its
route's terminal record and what that record counted. The relayed bytes are never changed
(REQ-7), and only the sidecar's own keys are read: text a model wrote is nested deeper.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

LINE_LIMIT = 4 * 1024 * 1024  # a longer line is dropped
SMALL_LINE = 64 * 1024  # up to this a line is outside the budget, and parsed where it arrives
BUDGET_LIMIT = 32 * 1024 * 1024  # for all the longer lines the sidecar holds, together
_FIGURE_LIMIT = 1 << 63  # Ollama's counts are Go int64s
_TYPES = ("application/json", "application/x-ndjson", "text/event-stream")
_EVENT_STREAM = "text/event-stream"
_DATA = b"data:"
_COMPLETED = b"event: response.completed"

Terminal = Literal["done", "success", "sentinel", "event"]
Verdict = Literal["ok", "failed", "unknown"]


class Budget:
    """The one bound on the long lines held, by every `Tail` and every parse not yet ended.
    Used on the event loop only."""

    def __init__(self, limit: int = BUDGET_LIMIT) -> None:
        self.free = limit

    def take(self, size: int) -> bool:
        if size > self.free:
            return False
        self.free -= size
        return True

    def give(self, size: int) -> None:
        self.free += size


class Line:
    """One completed line. Its share of the budget goes back once nothing holds it: the `Tail`
    holds it from the start, and a parse in a worker thread holds it too."""

    def __init__(self, data: bytes, event_stream: bool, budget: Budget, charged: int) -> None:
        self.data = data
        self._event_stream = event_stream
        self._budget = budget
        self._charged = charged
        self._holds = 1

    def hold(self) -> None:
        self._holds += 1

    def release(self) -> None:
        self._holds -= 1
        if not self._holds:
            self._budget.give(self._charged)

    def record(self) -> Mapping[str, object] | None:
        """The line's JSON object (after `data:` in an event stream), or None. Safe to call in
        a worker thread."""
        data = self.data
        if self._event_stream:
            data = data.removeprefix(b"data:")
        try:
            doc = json.loads(data)
        except (ValueError, RecursionError):
            return None
        return doc if isinstance(doc, dict) else None

    def has_error(self) -> bool:
        """Whether this is an object with a top-level `error` other than `null`."""
        doc = self.record()
        return doc is not None and doc.get("error") is not None


@dataclass(frozen=True)
class Counts:
    """The final record's own figures; None is absent or not a non-negative integer."""

    prompt: int | None = None
    completion: int | None = None
    load_ns: int | None = None
    explicit_load: bool = False  # answered `done_reason: "load"`, which has no load time


@dataclass(frozen=True)
class Reading:
    verdict: Verdict  # of the terminal record alone; an in-stream error is `Tail.failed`
    counts: Counts
    unobserved: bool  # the final record was dropped for its length: its counts are unknown


def terminal(path: bytes, event_stream: bool) -> Terminal | None:
    """The record a 2xx of this route must end with (§2.5 "Completion"), or None."""
    if path in (b"/api/generate", b"/api/chat"):
        return "done"
    if path in (b"/api/pull", b"/api/push", b"/api/create"):
        return "success"
    if not event_stream:
        return None
    if path in (b"/v1/chat/completions", b"/v1/completions"):
        return "sentinel"
    return "event" if path == b"/v1/responses" else None


def _media(headers: Mapping[str, str]) -> str:
    return headers.get("content-type", "").split(";")[0].strip().lower()


def event_stream(headers: Mapping[str, str]) -> bool:
    return _media(headers) == _EVENT_STREAM


def tail_for(status: int, headers: Mapping[str, str], budget: Budget) -> Tail | None:
    """A `Tail` for an answer that can be read: a 2xx with no content coding, in JSON, NDJSON
    or an event stream. `headers` must look names up without regard to case."""
    if not 200 <= status < 300 or "content-encoding" in headers or _media(headers) not in _TYPES:
        return None
    return Tail(budget, event_stream=event_stream(headers))


@dataclass(frozen=True)
class End:
    """How one answer ended, taken from its `Tail` by `end`."""

    line: Line | None  # the final record
    dropped: bool  # the final record was dropped for its length
    sentinel: bool  # a whole `data: [DONE]` frame followed it
    completed: bool  # the answer ends with a whole `response.completed` frame
    budget_dropped: bool
    event_stream: bool

    def large(self) -> bool:
        """Whether `read` parses a line too long to parse on the event loop."""
        return self.line is not None and len(self.line.data) > SMALL_LINE

    def read(self, path: bytes) -> Reading:
        """What the end shows. Safe to call in a worker thread."""
        doc = None if self.line is None else self.line.record()
        kind = terminal(path, self.event_stream)
        verdict: Verdict = "ok"
        if kind == "event":
            # its data must parse, unless it was dropped for its length
            if not self.completed or (doc is None and not self.dropped):
                verdict = "failed"
        elif kind == "sentinel":
            # the sentinel is checked first: a dropped line is too long to have been one
            if not self.sentinel:
                verdict = "failed"
            elif self.dropped:
                verdict = "unknown"
            # an answer may be the sentinel alone, but a data record before it must parse
            elif doc is None and self.line is not None:
                verdict = "failed"
        elif kind is not None:
            if self.dropped:
                verdict = "unknown"
            elif doc is None or not (
                doc.get("done") is True if kind == "done" else doc.get("status") == "success"
            ):
                verdict = "failed"
        # an answer without its terminal record counts nothing; a budget drop alone keeps them
        counts = _counts(path, doc) if verdict == "ok" else Counts()
        if verdict == "ok" and self.budget_dropped:
            verdict = "unknown"
        unobserved = self.dropped and path != b"/api/embeddings"
        return Reading(verdict, counts, unobserved)

    def release(self) -> None:
        """Give back the final line, once, after any `read` of it has ended."""
        if self.line is not None:
            self.line.release()


class Tail:
    """The end of one answer. `failed` is set once an in-stream error is seen. A line too long
    to check where it arrives is left for `take_pending`."""

    def __init__(self, budget: Budget, *, event_stream: bool) -> None:
        self.failed = False
        self.budget_dropped = False  # a line was lost to the budget: the answer is not known
        self._budget = budget
        self._event_stream = event_stream
        self._lines: list[Line | None] = []  # the last two; None is a dropped line
        self._pending: list[Line] = []
        # The SSE frame being read, which a blank line ends
        self._frame: tuple[bytes, ...] = ()  # the kind of each of its lines, kept or dropped
        self._closed: tuple[bytes, ...] = ()  # the same for the last ended frame
        self._after_cr = False  # an event stream's last chunk ended in CR
        self._start_line()

    def _start_line(self) -> None:
        self._partial = bytearray()
        self._head = b""  # the line's first bytes, kept even when the line is dropped
        self._charged = 0
        self._dropped = False

    def feed(self, chunk: bytes) -> None:
        # In an event stream CR, LF and CR LF each end a line, as a client reads it
        if self._event_stream and chunk:
            if self._after_cr:
                chunk = chunk.removeprefix(b"\n")  # the rest of a CR LF already taken
            self._after_cr = chunk.endswith(b"\r")
            chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        *whole, rest = chunk.split(b"\n")
        for piece in whole:
            self._append(piece)
            self._end_line()
        self._append(rest)

    def finish(self) -> None:
        """The answer has ended, which completes an unterminated last line but not its frame."""
        self._end_line(newline=False)

    def _append(self, piece: bytes) -> None:
        if len(self._head) < 5:
            self._head += piece[: 5 - len(self._head)]
        if self._dropped:
            return
        size = len(self._partial) + len(piece)
        if size > LINE_LIMIT:
            self._drop()
            return
        if size > SMALL_LINE:  # the whole line is charged, not only what is past the limit
            if not self._budget.take(size - self._charged):
                self.budget_dropped = True
                self._drop()
                return
            self._charged = size
        self._partial += piece

    def _drop(self) -> None:
        self._budget.give(self._charged)
        self._charged = 0
        self._partial = bytearray()
        self._dropped = True

    def _end_frame(self) -> None:
        if self._frame:
            self._closed = self._frame
        self._frame = ()

    def _end_line(self, *, newline: bool = True) -> None:
        line: Line | None = None
        if not self._dropped:
            data = bytes(self._partial).rstrip(b"\r")
            if not data:  # an empty line is not one of the last two
                self._budget.give(self._charged)
                self._start_line()
                if newline:
                    self._end_frame()
                return
            line = Line(data, self._event_stream, self._budget, self._charged)
            self._check(line)
        if self._head == b"data:":
            kind = _DATA
        elif line is not None and line.data == _COMPLETED:
            kind = _COMPLETED
        else:
            kind = b""
        self._frame = (*self._frame, kind)[:3]  # no terminal frame has more than two
        # in an event stream only a data line can be a record, so no other line may hide one
        if self._event_stream and self._head != _DATA:
            if line is not None:
                line.release()
            self._start_line()
            return
        self._lines.append(line)
        if len(self._lines) > 2:
            old = self._lines.pop(0)
            if old is not None:
                old.release()
        self._start_line()

    def _check(self, line: Line) -> None:
        if self._event_stream and line.data.startswith(b"event:"):
            if line.data == b"event: response.failed":
                self.failed = True
        if self.failed or b'"error"' not in line.data:
            return
        if len(line.data) <= SMALL_LINE:
            self.failed = line.has_error()
        else:
            line.hold()
            self._pending.append(line)

    def take_pending(self) -> list[Line]:
        """The long lines still to be checked for an error. The caller runs `has_error` off the
        event loop, then `release`s each."""
        pending, self._pending = self._pending, []
        return pending

    def end(self) -> End:
        """The answer's end, after `finish`. It holds the final line for itself, so a parse in
        a worker thread is unaffected by `close`. The caller `release`s it."""
        lines = self._lines
        last = lines[-1] if lines else None
        done = self._event_stream and last is not None and last.data == b"data: [DONE]"
        if done:
            lines = lines[:-1]  # the final record is the line before it
        frame = None if self._frame else self._closed  # an unfinished frame was never sent
        final = lines[-1] if lines else None
        if final is not None:
            final.hold()
        return End(
            final,
            dropped=bool(lines) and final is None,
            sentinel=done and frame == (_DATA,),
            completed=frame == (_COMPLETED, _DATA),
            budget_dropped=self.budget_dropped,
            event_stream=self._event_stream,
        )

    def close(self) -> None:
        """Give back what the `Tail` holds. A pending parse or an `End` keeps its own line."""
        for line in self._lines:
            if line is not None:
                line.release()
        for line in self.take_pending():
            line.release()
        self._lines = []
        self._drop()


def _figure(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < _FIGURE_LIMIT else None


def _counts(path: bytes, doc: Mapping[str, object] | None) -> Counts:
    if doc is None:
        return Counts()
    if path.startswith(b"/v1/"):
        usage = doc.get("usage")
        if not isinstance(usage, dict):
            return Counts()
        return Counts(_figure(usage.get("prompt_tokens")), _figure(usage.get("completion_tokens")))
    return Counts(
        _figure(doc.get("prompt_eval_count")),
        _figure(doc.get("eval_count")),
        _figure(doc.get("load_duration")),
        doc.get("done_reason") == "load",
    )
