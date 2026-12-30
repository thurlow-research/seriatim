"""Watches the module under test for a rebound name while a generated test runs (#335; README.md,
"Bindings while the test runs").

The protected names are those the imported module binds to anything but a function, class or
module, and those a ``global`` statement names.  ``sys.monitoring`` compares the objects they are
bound to at every instruction, call, return and raise, in every thread.  A change counts as the
module's own only if some thread has just run a ``global`` store or delete of that name, in the
module's own code.  With other threads running, such a change cannot be told from another's write,
so the watching is not whole.  The first import is watched as it runs.  Running the module's body
again is a rebinding too.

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
STAR = "*"  # what ``from x import *`` writes: any name
# What the import system binds, not the module's own code.
IMPORTS = frozenset(
    "__name__ __doc__ __package__ __loader__ __spec__ __file__ __cached__ __builtins__".split()
)
# Those, and what the interpreter may bind while a module's body runs.
INTERPRETER = IMPORTS | frozenset(
    "__path__ __annotations__ __annotate__ __conditional_annotations__ __warningregistry__".split()
)
CODE_TYPES = (types.FunctionType, types.BuiltinFunctionType, type, types.ModuleType)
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


def _importing(namespace: dict[str, Any]) -> bool:
    """Whether ``namespace`` is a module the import system is loading, not a run of its file."""
    spec = namespace.get("__spec__")
    module = sys.modules.get(getattr(spec, "name", ""))
    return getattr(spec, "_initializing", False) and getattr(module, "__dict__", None) is namespace


class Watcher:
    """``rebound`` holds each protected name that something other than the module rebinds."""

    def __init__(self, path: str) -> None:
        self.path = os.path.realpath(path)
        # Keys only, in the order seen.  Sent after the watching, so no callback takes a send lock.
        self.rebound: dict[str, None] = {}
        self.loaded = False  # the import ended, and the names it bound are watched
        self.broken = False
        self.loading: types.CodeType | None = None
        self.seen = False  # the module's body has started
        self.earlier: set[types.CodeType] = set()  # module bodies run before it
        self.namespace: dict[str, Any] = {}
        self.names: tuple[str, ...] = ()
        self.values: list[Any] = []
        self.before: dict[str, Any] = {}  # while the body runs: what each name was last bound to
        self.declared: set[str] = set()  # the names a ``global`` statement names
        self.replaced: list[tuple[str, Any]] = []  # names another rebound while the body ran
        self.own: dict[int, types.CodeType] = {}  # held, so that no other code gets its id
        self.copies: set[types.CodeType] = set()  # equal code is the module's, wherever compiled
        self.function_names: set[str] = set()  # a cheap test before the code is compared
        self.stores: dict[tuple[int, int], str] = {}  # (code id, offset): the global it writes
        self.last: dict[int, tuple[int, int] | None] = {}  # by thread: its last instruction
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
        held = sys.monitoring.get_tool(TOOL) is not None
        intact = sys.monitoring.get_tool(TOOL) == NAME
        if held:
            intact = sys.monitoring.get_events(TOOL) == ASKED and intact
            # Before the last check, which would otherwise run itself and wait on its own lock.
            sys.monitoring.set_events(TOOL, 0)
        self._guard(self._check)
        intact = intact and not self.broken
        if held:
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
                module = sys._getframe(1)
                self._guard(lambda: self._body_started(code, module.f_globals))

        def returned(code: types.CodeType, offset: int, value: object) -> None:
            self._event(None)
            if code is self.loading:
                self._guard(self._snapshot)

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
        if self.loading is None:
            if all(map(is_, self._now(), self.values)):
                return
            with self.lock:
                self._compare()
            return
        before = self.before
        bound = map(self.namespace.get, before, repeat(MISSING))
        if len(self.namespace) == len(before) and all(map(is_, bound, before.values())):
            return
        with self.lock:
            if self.loading is None:  # the import ended while this thread waited
                self._compare()
            else:
                self._record()

    def _compare(self) -> None:
        """After the import, with the lock held: the protected names against their last values."""
        # Read the values before the writes: another thread may store between the two.
        for index, value in enumerate(list(self._now())):
            if value is not self.values[index]:
                self.values[index] = value
                if self._foreign(self.names[index]):
                    self.rebound[self.names[index]] = None

    def _record(self) -> None:
        """During the import, with the lock held: note what another has bound since last time."""
        before, self.before = self.before, self.namespace.copy()
        for name in before.keys() | self.before.keys():
            old = before.get(name, MISSING)
            if self.before.get(name, MISSING) is not old and self._foreign(name):
                self.replaced.append((name, old))

    def _foreign(self, name: str) -> bool:
        """Whether a change to ``name`` is not the module's own; unclear with other threads."""
        writers = {
            thread
            for thread, ran in list(self.last.items())
            if ran and self.stores.get(ran) in (name, STAR)
        }
        if writers and len(sys._current_frames()) > 1:
            self.broken = True  # any of them may have written the value that is there now
            return False
        return threading.get_ident() not in writers

    def _code_started(self, code: types.CodeType, namespace: dict[str, Any]) -> None:
        """The module's logic run on a copy of its names is as good as rebinding them."""
        if namespace is not self.namespace and code in self.copies:
            self.rebound[COPY] = None

    def _body_started(self, code: types.CodeType, namespace: dict[str, Any]) -> None:
        is_file = os.path.realpath(code.co_filename) == self.path
        if self.seen:
            # The same body compiled under another name is still a second run of it.
            if is_file or (namespace is self.namespace and code in self.copies):
                self.rebound[RELOAD] = None
            return
        if not (is_file and _importing(namespace)):
            self.earlier.add(code)
            self.broken = self.broken or is_file  # the file ran unwatched, before any import
            return
        # The same body run before the import, compiled under another name.
        self.broken = self.broken or code in self.earlier
        self.seen = True
        with open(self.path, "rb") as source:
            tree = ast.parse(source.read())
        globals_ = (node for node in ast.walk(tree) if isinstance(node, ast.Global))
        self.declared = {name for node in globals_ for name in node.names}
        for each in _codes(code):
            self.own[id(each)] = each
            self.copies.add(each)
            self.function_names.add(each.co_name)
            # The body binds the module's names by name too; a class's body binds its own.
            writes: tuple[str, ...] = ("STORE_GLOBAL", "DELETE_GLOBAL")
            if each is code:
                writes += ("STORE_NAME", "DELETE_NAME")
            for item in dis.get_instructions(each):
                if item.opname in writes:
                    self.stores[(id(each), item.offset)] = item.argval
                elif item.argrepr == "INTRINSIC_IMPORT_STAR":
                    self.stores[(id(each), item.offset)] = STAR
        self.namespace, self.before = namespace, namespace.copy()
        self.loading = code

    def _snapshot(self) -> None:
        with self.lock:
            # One copy gives both the last changes and the values watched from now on, so no
            # other thread's write can fall between the two.
            self._record()
            bound = self.before
            data = {
                name
                for name, value in bound.items()
                if name not in IMPORTS and not isinstance(value, CODE_TYPES)
            }
            names = tuple(sorted(data | self.declared))
            for name, old in self.replaced:
                # A first binding counts for a protected name; a replaced value counts too.
                if old is MISSING:
                    counts = name in names and name not in INTERPRETER
                else:
                    counts = name in names or not isinstance(old, CODE_TYPES)
                    counts = counts and name not in IMPORTS
                if counts or name in self.declared:
                    self.rebound[name] = None
            self.values = [bound.get(name, MISSING) for name in names]
            self.names = names
            self.loading, self.loaded = None, True
