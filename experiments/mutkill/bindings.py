"""Watches the module under test for a rebound name while a generated test runs (#335; README.md,
"Bindings while the test runs").

The protected names are those the imported module binds to anything but a function, class or
module, and those a ``global`` statement names.  ``sys.monitoring`` compares the objects they are
bound to at every instruction, call, return and raise, in every thread.  A change counts as the
module's own only if some thread has just run a ``global`` store or delete of that name, in the
module's own code.  Running the module's body again is a rebinding too.

It runs in the test's process, so nothing here is proof against the test.
"""

from __future__ import annotations

import ast
import dis
import os
import sys
import threading
import types
from collections.abc import Callable, Iterator
from itertools import repeat
from operator import is_
from typing import Any

TOOL = 4  # a tool id that coverage, debuggers and profilers leave free
NAME = "mutkill"
RELOAD = "<module body>"  # what a second run of the module's body is reported as
COPY = "<copy>"  # what the module's code run with other globals is reported as
MISSING = object()
# What the import system binds, not the module's own code.
IMPORTS = frozenset(
    "__name__ __doc__ __package__ __loader__ __spec__ __file__ __cached__ __builtins__".split()
)
EVENTS = sys.monitoring.events
# C_RETURN and C_RAISE come with CALL, and cannot be asked for alone.
ASKED = (
    EVENTS.INSTRUCTION
    | EVENTS.PY_START
    | EVENTS.PY_RESUME
    | EVENTS.PY_RETURN
    | EVENTS.PY_YIELD
    | EVENTS.PY_UNWIND
    | EVENTS.PY_THROW
    | EVENTS.RAISE
    | EVENTS.EXCEPTION_HANDLED
    | EVENTS.CALL
)


def _codes(code: types.CodeType) -> Iterator[types.CodeType]:
    yield code
    for constant in code.co_consts:
        if isinstance(constant, types.CodeType):
            yield from _codes(constant)


class Watcher:
    """``report`` is told each protected name that something other than the module rebinds."""

    def __init__(self, path: str, report: Callable[[str], None]) -> None:
        self.path = os.path.realpath(path)
        self.report = report
        self.broken = False
        self.loading: types.CodeType | None = None
        self.seen = False  # the module's body has started
        self.namespace: dict[str, Any] = {}
        self.names: tuple[str, ...] = ()
        self.values: list[Any] = []
        self.own: dict[int, types.CodeType] = {}  # held, so that no other code gets its id
        self.copies: set[types.CodeType] = set()  # equal code is the module's, wherever compiled
        self.function_names: set[str] = set()  # a cheap test before the code is compared
        self.stores: dict[tuple[int, int], str] = {}  # (code id, offset): the global it writes
        self.last: dict[int, tuple[int, int] | None] = {}  # by thread: its last instruction
        self.told: set[str] = set()
        self.lock = threading.Lock()
        self.callbacks = self._callbacks()

    def start(self) -> None:
        loaded = (getattr(m, "__file__", None) for m in list(sys.modules.values()))
        if any(f and os.path.realpath(f) == self.path for f in loaded):
            self.broken = True  # its names were bound before anything watched them
        sys.monitoring.use_tool_id(TOOL, NAME)
        for event, callback in self.callbacks.items():
            sys.monitoring.register_callback(TOOL, event, callback)
        sys.monitoring.set_events(TOOL, ASKED)

    def close(self) -> bool:
        """Stop watching; False if the watching was not whole to the end."""
        self._check()
        intact = not self.broken and sys.monitoring.get_tool(TOOL) == NAME
        if sys.monitoring.get_tool(TOOL) is not None:
            intact = intact and sys.monitoring.get_events(TOOL) == ASKED
            sys.monitoring.set_events(TOOL, 0)
            for event, callback in self.callbacks.items():
                intact = sys.monitoring.register_callback(TOOL, event, None) is callback and intact
            sys.monitoring.free_tool_id(TOOL)
        return intact

    def _callbacks(self) -> dict[int, Callable[..., None]]:
        def instruction(code: types.CodeType, offset: int) -> None:
            self._event((id(code), offset))

        def other(*_: object) -> None:
            self._event(None)

        def started(code: types.CodeType, offset: int) -> None:
            self._event(None)
            if code.co_name in self.function_names:
                frame = sys._getframe(1)
                self._guard(lambda: self._code_started(code, frame.f_globals))
            if code.co_name == "<module>":
                self._guard(lambda: self._body_started(code))

        def returned(code: types.CodeType, offset: int, value: object) -> None:
            self._event(None)
            if code is self.loading:
                frame = sys._getframe(1)
                self._guard(lambda: self._snapshot(code, frame.f_globals))

        callbacks: dict[int, Callable[..., None]] = dict.fromkeys(
            (
                EVENTS.PY_RESUME,
                EVENTS.PY_YIELD,
                EVENTS.PY_UNWIND,
                EVENTS.PY_THROW,
                EVENTS.RAISE,
                EVENTS.EXCEPTION_HANDLED,
                EVENTS.CALL,
                EVENTS.C_RETURN,
                EVENTS.C_RAISE,
            ),
            other,
        )
        callbacks[EVENTS.INSTRUCTION] = instruction
        callbacks[EVENTS.PY_START] = started
        callbacks[EVENTS.PY_RETURN] = returned
        return callbacks

    def _guard(self, step: Callable[[], None]) -> None:
        """A failure here must not pass for a run in which nothing changed."""
        try:
            step()
        except BaseException:
            self.broken = True

    def _event(self, ran: tuple[int, int] | None) -> None:
        self._guard(self._check)
        self.last[threading.get_ident()] = ran

    def _now(self) -> Iterator[Any]:
        return map(self.namespace.get, self.names, repeat(MISSING))

    def _check(self) -> None:
        if all(map(is_, self._now(), self.values)):
            return
        with self.lock:
            # Read the values before the writes: another thread may store between the two.
            now = list(self._now())
            # The names whose ``global`` write some thread has just run, in the module's code.
            written = {self.stores.get(ran) for ran in list(self.last.values()) if ran}
            for index, value in enumerate(now):
                if value is not self.values[index]:
                    self.values[index] = value
                    if self.names[index] not in written:
                        self._tell(self.names[index])

    def _tell(self, name: str) -> None:
        if name not in self.told:
            self.told.add(name)
            self.report(name)

    def _code_started(self, code: types.CodeType, namespace: dict[str, Any]) -> None:
        """The module's logic run on a copy of its names is as good as rebinding them."""
        if namespace is not self.namespace and code in self.copies:
            self._tell(COPY)

    def _body_started(self, code: types.CodeType) -> None:
        if os.path.realpath(code.co_filename) != self.path:
            return
        if self.seen:
            self._tell(RELOAD)
        else:
            self.seen, self.loading = True, code

    def _snapshot(self, body: types.CodeType, namespace: dict[str, Any]) -> None:
        with open(self.path, "rb") as source:
            tree = ast.parse(source.read())
        globals_ = (node for node in ast.walk(tree) if isinstance(node, ast.Global))
        declared = {name for node in globals_ for name in node.names}
        code_types = (types.FunctionType, types.BuiltinFunctionType, type, types.ModuleType)
        data = {
            name
            for name, value in list(namespace.items())
            if name not in IMPORTS and not isinstance(value, code_types)
        }
        for code in _codes(body):
            self.own[id(code)] = code
            self.copies.add(code)
            self.function_names.add(code.co_name)
            for item in dis.get_instructions(code):
                if item.opname in ("STORE_GLOBAL", "DELETE_GLOBAL"):
                    self.stores[(id(code), item.offset)] = item.argval
        names = tuple(sorted(data | declared))
        self.values = [namespace.get(name, MISSING) for name in names]
        self.namespace, self.names = namespace, names
        self.loading = None
