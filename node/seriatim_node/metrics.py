"""The sidecar's metrics file (SPEC REQ-67; TD-slice-4d §2.1, §2.2).

`Registry` holds the counters and histograms and renders the Prometheus text format.
`Sources` reads the gauges' figures, without ever delaying a write. `Writer`
replaces `seriatim_node.prom` in the textfile collector's directory every 15 s. The sidecar
opens no port and adds no route for this, and nothing here may stop it serving: every failure
of a write is logged and the loop goes on.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import itertools
import math
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import httpx

from seriatim_node import status as st
from seriatim_node.app import RequestLog, _held, _lock
from seriatim_node.gate import Gate, SlotState
from seriatim_node.num_ctx import normalise_name

if TYPE_CHECKING:
    from seriatim_node.admin import AdminSwitch
    from seriatim_node.capacity import CapacitySampler
    from seriatim_node.exposure import ExposureMonitor

PREFIX = "seriatim_node_"
NAME = "seriatim_node.prom"
LOCK_NAME = f".{NAME}.lock"
INTERVAL_S = 15.0  # REQ-67's, not a setting
WARN_EVERY_S = 60.0
REPLACE_RETRIES = 5  # Windows only: a reader that holds the file refuses the replace
REPLACE_WAIT_S = 0.1

# The codes the sidecar can answer with, or write into a stream: ADR-001 §5.4's `sidecar` and
# `both` rows (MN5). `app.ErrorCode` mirrors the whole contract, the gateway's codes included.
SIDECAR_CODES = (
    "GPU_BUSY", "BAD_PATH", "AUTH_AMBIGUOUS", "BAD_REQUEST_BODY", "NUM_CTX_AMBIGUOUS",
    "NUM_CTX_UNSUPPORTED_ROUTE", "AUTH_MISSING", "AUTH_INVALID", "FORBIDDEN_SCOPE",
    "PEER_NOT_ALLOWED", "NOT_FOUND", "METHOD_NOT_ALLOWED", "REQUEST_BODY_TIMEOUT",
    "UPLOAD_INTERRUPTED", "BODY_TOO_LARGE", "NUM_CTX_EXCEEDS_LIMIT", "INTERNAL",
    "UPSTREAM_UNAVAILABLE", "UPSTREAM_PROTOCOL_ERROR", "NODE_STARTING", "NODE_OFFLINE",
    "EXPOSURE_UNVERIFIED", "OLLAMA_EXPOSED", "NODE_SATURATED", "LOCK_HOLD_EXCEEDED",
    "HTTP_VERSION_UNSUPPORTED", "UPSTREAM_STREAM_BROKEN",
)  # fmt: skip
KINDS = ("gated", "ungated", "seriatim", "unclassified")
STATUSES = ("1xx", "2xx", "3xx", "4xx", "5xx", "none")
ADMISSIONS = ("acquired", "busy", "rejected", "refused")
DRAINS = ("disconnect", "deadline", "upstream_error", "cancel")
HOLD_BUCKETS = (1, 5, 15, 60, 300, 900, 3600)  # seconds (REQ-67)
LATENCY_BUCKETS = (0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 900, 3600)  # and loads
RESULTS = ("ok", "failed", "unknown")
LABEL_LIMIT = 256  # a `model` label's characters, and the models that get residency series
# Ollama's `/api/ps` sizes are Go int64s; a longer integer could not be rendered.
FIGURE_LIMIT = 1 << 63
_HOST = re.compile(r"[A-Za-z0-9_.-]+(:[0-9]+)?")
_MODEL = re.compile(r"([A-Za-z0-9_-]+/)?[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)?")


@dataclass(frozen=True)
class Gauge:
    """One gauge family as it is now. A series whose value is None is left out, and gauges are
    never stored, so one that no longer applies is simply absent."""

    name: str  # without the prefix
    help: str
    samples: Sequence[tuple[Mapping[str, str], float | None]]


@dataclass
class _Family:
    help: str
    kind: str  # "counter" or "histogram"
    labels: tuple[str, ...]
    fixed: Mapping[str, Sequence[str]]
    buckets: tuple[float, ...] = ()
    # A counter's value, or a histogram's count in each bucket, then its sum and its count.
    series: dict[tuple[str, ...], list[float]] = field(default_factory=dict)

    def key(self, values: Mapping[str, str]) -> tuple[str, ...]:
        if set(values) != set(self.labels):
            raise ValueError(f"the labels are {self.labels}, not {tuple(sorted(values))}")
        for label, allowed in self.fixed.items():
            if values[label] not in allowed:
                raise ValueError(f"{label} cannot be {values[label]!r}")
        return tuple(values[label] for label in self.labels)


def _number(value: float) -> str:
    """`value` as the text format writes it: a whole number without a decimal point."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return str(int(value)) if value == int(value) else repr(float(value))


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _line(name: str, labels: Iterable[tuple[str, str]], value: float) -> str:
    pairs = ",".join(f'{label}="{_escape(text)}"' for label, text in labels)
    return f"{name}{{{pairs}}} {_number(value)}" if pairs else f"{name} {_number(value)}"


class Known:
    """The `model` labels counters and histograms may use: at most 256, each learnt from
    Ollama, never from a client's word alone (TD-slice-4d §2.4)."""

    def __init__(self) -> None:
        self._labels: set[str] = set()

    def add(self, label: str) -> None:
        if label != "other" and len(self._labels) < LABEL_LIMIT:
            self._labels.add(label)

    def label(self, label: str) -> str:
        return label if label in self._labels else "other"


class Registry:
    """The counters and histograms. Every method is synchronous and never awaits, and it is
    used on the event loop only, so it needs no lock. An update of an undeclared family, label
    set or fixed label value raises, so a typo fails a test. A NaN or infinite update is
    dropped (kept, it would spoil its counter or sum until a restart), as is a negative counter
    increment (Prometheus reads a counter that falls as a reset)."""

    def __init__(self, node_version: str) -> None:
        self._version = node_version
        self._families: dict[str, _Family] = {}
        self.known = Known()

    def _declare(self, name: str, family: _Family) -> None:
        if name in self._families:
            raise ValueError(f"{name} is already declared")
        self._families[name] = family

    def counter(
        self,
        name: str,
        help: str,
        labels: Sequence[str] = (),
        fixed: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        """Declare a counter. One whose label values are all fixed (or that has no label)
        starts at 0 for every value, so `rate()` works from the first event."""
        fixed = fixed or {}
        family = _Family(help, "counter", tuple(labels), fixed)
        self._declare(name, family)
        if set(fixed) == set(labels):
            for values in itertools.product(*(fixed[label] for label in labels)):
                family.series[values] = [0]

    def histogram(
        self, name: str, help: str, buckets: Sequence[float], labels: Sequence[str] = ()
    ) -> None:
        """Declare a histogram with these upper bounds; `+Inf` is added."""
        self._declare(name, _Family(help, "histogram", tuple(labels), {}, tuple(buckets)))

    def inc(self, name: str, amount: float = 1, /, **labels: str) -> None:
        family = self._families[name]
        if family.kind != "counter":
            raise ValueError(f"{name} is not a counter")
        key = family.key(labels)
        if math.isfinite(amount) and amount >= 0:
            family.series.setdefault(key, [0])[0] += amount

    def observe(self, name: str, value: float, /, **labels: str) -> None:
        family = self._families[name]
        if family.kind != "histogram":
            raise ValueError(f"{name} is not a histogram")
        size = len(family.buckets)
        key = family.key(labels)
        if not math.isfinite(value):
            return
        series = family.series.setdefault(key, [0] * (size + 2))
        for index, bound in enumerate(family.buckets):
            if value <= bound:
                series[index] += 1
                break
        series[size] += value
        series[size + 1] += 1

    def render(self, gauges: Iterable[Gauge]) -> bytes:
        """The Prometheus text format: `# HELP` and `# TYPE` for every family, families and
        series in a stable order, a final newline and no timestamps. `build_info` is added."""
        blocks: dict[str, list[str]] = {}

        def block(name: str, help: str, kind: str) -> list[str]:
            if name in blocks:
                raise ValueError(f"{name} appears twice")
            blocks[name] = [f"# HELP {PREFIX}{name} {_help(help)}", f"# TYPE {PREFIX}{name} {kind}"]
            return blocks[name]

        build = Gauge("build_info", "The sidecar's version.", [({"version": self._version}, 1)])
        for gauge in (build, *gauges):
            lines = block(gauge.name, gauge.help, "gauge")
            for labels, value in sorted(gauge.samples, key=lambda s: sorted(s[0].items())):
                if value is not None:
                    lines.append(_line(PREFIX + gauge.name, labels.items(), value))
        for name, family in self._families.items():
            lines = block(name, family.help, family.kind)
            full = PREFIX + name
            for key, series in sorted(family.series.items()):
                pairs = list(zip(family.labels, key, strict=True))
                if family.kind == "counter":
                    lines.append(_line(full, pairs, series[0]))
                    continue
                total: float = 0
                for bound, count in zip(family.buckets, series, strict=False):
                    total += count
                    le = ("le", _number(bound))
                    lines.append(_line(f"{full}_bucket", [*pairs, le], total))
                lines.append(_line(f"{full}_bucket", [*pairs, ("le", "+Inf")], series[-1]))
                lines.append(_line(f"{full}_sum", pairs, series[-2]))
                lines.append(_line(f"{full}_count", pairs, series[-1]))
        return "".join(line + "\n" for name in sorted(blocks) for line in blocks[name]).encode()


def node_registry(node_version: str) -> Registry:
    """A registry with the sidecar's counters and histograms declared (TD-slice-4d §2.3, §3).
    Every label value is fixed, so each counter's series starts at 0."""
    registry = Registry(node_version)
    for name, help, labels in (
        ("requests_total", "HTTP requests received.", {"kind": KINDS, "status": STATUSES}),
        ("errors_total", "Errors the sidecar made.", {"error_code": SIDECAR_CODES}),
        ("admissions_total", "Gated requests at admission.", {"result": ADMISSIONS}),
        ("drains_total", "Slots that went to draining.", {"cause": DRAINS}),
    ):
        registry.counter(name, help, tuple(labels), labels)
    registry.histogram("hold_seconds", "How long a slot was held.", HOLD_BUCKETS)
    registry.counter(
        "request_results_total",
        "How requests ended.",
        ("kind", "result"),
        {"kind": ("gated", "ungated"), "result": RESULTS},
    )
    registry.counter(
        "model_requests_total",
        "Gated requests by model.",
        ("model", "status"),
        {"status": STATUSES},
    )
    registry.counter(
        "model_tokens_total",
        "Tokens Ollama counted.",
        ("model", "direction"),
        {"direction": ("prompt", "completion")},
    )
    registry.counter("model_loads_total", "Model loads.", ("model",))
    registry.counter(
        "model_usage_unobserved_total", "Answers whose counts were not read.", ("model",)
    )
    for name, help in (
        ("request_duration_seconds", "From arrival to the answer's end."),
        ("time_to_first_byte_seconds", "From arrival to the first byte relayed."),
    ):
        registry.histogram(name, help, LATENCY_BUCKETS, ("kind", "model"))
    registry.histogram(
        "model_load_seconds", "How long a model took to load.", LATENCY_BUCKETS, ("model",)
    )
    return registry


def liveness(up: bool, now: float) -> list[Gauge]:
    """The two gauges that tell a live sidecar from a stopped one or a dead writer."""
    return [
        Gauge("up", "1 while the sidecar runs, 0 once it has shut down.", [({}, int(up))]),
        Gauge("metrics_timestamp_seconds", "When this file was written.", [({}, now)]),
    ]


def model_label(name: str) -> str:
    """`name` as a `model` label (TD-slice-4d §2.4): Ollama's short form, without a registry
    host, or `other` for anything that isn't `[namespace/]model[:tag]`."""
    if len(name) > LABEL_LIMIT:
        return "other"
    # The parts are told apart in the name as sent: stripping a prefix first moves them.
    parts = name.split("/")
    # `host/namespace/model`: the address never reaches the file
    if len(parts) == 3 and not _HOST.fullmatch(parts.pop(0)):
        return "other"
    name = "/".join(parts)
    if not _MODEL.fullmatch(name):
        return "other"
    name = normalise_name(name)
    return name if len(name) <= LABEL_LIMIT else "other"


def _figure(value: object) -> int | None:
    """A non-negative integer (a boolean is not one), or None."""
    return value if type(value) is int and 0 <= value < FIGURE_LIMIT else None


def residency_gauges(models: Sequence[Mapping[str, object]]) -> list[Gauge]:
    """What `/api/ps` lists as loaded, one series for each safe label of its own (TD-slice-4d
    §2.4). An entry with no such label, one whose label another entry has, and any past the
    first 256 in label order, is only counted: two models are never summed."""
    labelled: dict[str, list[Mapping[str, object]]] = {}
    unlabelled = 0
    for entry in models:
        name = entry.get("name")
        label = model_label(name) if isinstance(name, str) and name else "other"
        if label == "other":
            unlabelled += 1
        else:
            labelled.setdefault(label, []).append(entry)
    shown: list[tuple[str, Mapping[str, object]]] = []
    for label in sorted(labelled):
        entries = labelled[label]
        if len(entries) == 1 and len(shown) < LABEL_LIMIT:
            shown.append((label, entries[0]))
        else:
            unlabelled += len(entries)

    def family(name: str, help: str, key: str) -> Gauge:
        return Gauge(name, help, [({"model": m}, _figure(e.get(key))) for m, e in shown])

    return [
        Gauge(
            "model_resident", "1 while the model is loaded.", [({"model": m}, 1) for m, _ in shown]
        ),
        family("model_resident_bytes", "A loaded model's bytes in GPU memory.", "size_vram"),
        family("model_size_bytes", "A loaded model's size.", "size"),
        family("model_context_length", "A loaded model's context length.", "context_length"),
        Gauge(
            "model_residents_unlabelled",
            "Loaded models with no series of their own.",
            [({}, unlabelled)],
        ),
    ]


def capacity_gauges(report: Mapping[str, Any]) -> list[Gauge]:
    """The sampler's report (TD-slice-4b §2.5); a `null` figure is left out."""
    measured = datetime.fromisoformat(report["measured_at"]).timestamp()
    devices = [
        ({"index": str(d["index"]), "kind": kind}, _figure(d[f"{kind}_bytes"]))
        for d in report["devices"]
        for kind in ("total", "free", "usable")
    ]
    return [
        Gauge(
            "capacity_usable_bytes",
            "The memory a model can use.",
            [({}, _figure(report["usable_bytes"]))],
        ),
        Gauge(
            "capacity_measured_timestamp_seconds",
            "When the capacity was measured.",
            [({}, measured)],
        ),
        Gauge(
            "capacity_source", "What measured the capacity.", [({"source": report["source"]}, 1)]
        ),
        Gauge("device_memory_bytes", "A GPU's memory.", devices),
    ]


class Sources:
    """Where the gauges' figures come from (TD-slice-4d §2.3). The gate, the switch and the
    monitor are read at each write. Ollama and the capacity sampler are each read by a task of
    their own, so a write never waits for either: it takes the last completed result."""

    def __init__(
        self,
        gate: Gate,
        admin: AdminSwitch,
        exposure: ExposureMonitor,
        capacity: CapacitySampler,
        client: httpx.AsyncClient,  # this object's own, or a read could starve status
        timeout_s: float,
        log: RequestLog,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        known: Known | None = None,
    ) -> None:
        self._known = known if known is not None else Known()
        self._gate = gate
        self._admin = admin
        self._exposure = exposure
        self._capacity = capacity
        self.client = client
        self._timeout_s = timeout_s
        self._log = log
        self._clock = clock
        self._sleep = sleep
        self._ollama: tuple[st.Read, st.Read] | None = None
        self._warned_at = -math.inf

    async def run_ollama(self) -> None:
        await self._every(self.read_ollama)

    async def run_capacity(self) -> None:
        await self._every(self.read_capacity)

    async def read_ollama(self) -> None:
        # No `before_ps`: a metrics read never touches the hand-over light.
        try:
            self._ollama = await st.read_ollama(self.client, self._timeout_s)
        except Exception:
            # The last sample is no longer known to be true: report unreachable (#608 F1).
            failed: st.Read = (None, st.OLLAMA_UNREACHABLE)
            self._ollama = (failed, failed)
            raise
        for label in sorted(self.listed() or ()):
            self._known.add(label)

    def listed(self) -> frozenset[str] | None:
        """The labels the last `/api/ps` read listed, or None if it gave no list."""
        if self._ollama is None:
            return None
        models, _ = st.loaded_models(*self._ollama[1])
        if models is None:
            return None
        names = (entry.get("name") for entry in models)
        return frozenset(model_label(n) for n in names if isinstance(n, str) and n)

    async def read_capacity(self) -> None:
        await self._capacity.get()

    async def _every(self, read: Callable[[], Awaitable[None]]) -> None:
        """`read`, from one start to the next every 15 s. A failure is logged, at most once a
        minute, and never reaches the lifespan's task group."""
        while True:
            started = self._clock()
            try:
                await read()
            except Exception as exc:
                if self._clock() - self._warned_at >= WARN_EVERY_S:
                    self._warned_at = self._clock()
                    with contextlib.suppress(Exception):
                        error = f"{type(exc).__name__}: {exc}"
                        self._log.event("metrics", level="WARNING", error=error)
            await self._sleep(max(0.0, started + INTERVAL_S - self._clock()))

    def gauges(self) -> list[Gauge]:
        counts = dict.fromkeys(SlotState, 0)
        for view in self._gate.slots():
            counts[view.state] += 1
        gauges = [
            Gauge("slots", "Slots in each state.", [({"state": s}, n) for s, n in counts.items()]),
            Gauge("starting", "1 in the startup quarantine.", [({}, int(self._gate.starting()))]),
            Gauge("admin_offline", "1 while switched offline.", [({}, int(self._admin.offline))]),
            Gauge(
                "exposure",
                "What the last exposure check found.",
                [({"state": self._exposure.current()}, 1)],
            ),
        ]
        if self._ollama is not None:
            version_read, ps_read = self._ollama
            reachable = int(st.ollama_version(version_read) is not None)
            gauges.append(Gauge("ollama_reachable", "1 if Ollama answers.", [({}, reachable)]))
            models, _ = st.loaded_models(*ps_read)
            if models is not None:
                gauges.extend(residency_gauges(models))
        report = self._capacity.last()
        if report is not None:
            gauges.extend(capacity_gauges(report))
        return gauges


def _replace(
    source: Path,
    target: Path,
    *,
    windows: bool = sys.platform == "win32",
    replace: Callable[[Path, Path], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """`os.replace`; on Windows a `PermissionError` is retried 5 times, 100 ms apart."""
    replace = replace or os.replace
    for _ in range(REPLACE_RETRIES if windows else 0):
        try:
            replace(source, target)
            return
        except PermissionError:
            sleep(REPLACE_WAIT_S)
    replace(source, target)


def _open_lock(path: Path) -> int:
    """The lock file's descriptor, never opened through a link (TD-slice-4d §2.2). Windows has
    no `O_NOFOLLOW`: `FILE_FLAG_OPEN_REPARSE_POINT` opens a link itself, not its target, and
    that is then refused."""
    if sys.platform != "win32":
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    handle = create(
        str(path),
        0xC0000000,  # GENERIC_READ | GENERIC_WRITE
        0x3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
        None,
        4,  # OPEN_ALWAYS
        0x00200080,  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_ATTRIBUTE_NORMAL
        None,
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR)  # from here the descriptor owns it
    except BaseException:
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(handle)
        raise
    try:
        if os.fstat(fd).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(errno.ELOOP, "the lock file is a link", str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


class Writer:
    """Writes `snapshot(up)` to `directory` every `interval_s`, under an exclusive lock, so two
    sidecars never share the file. The snapshot is taken on the event loop; the file calls run
    in a daemon thread, so a hung directory stalls neither the loop nor shutdown, and while one
    write runs no other starts."""

    def __init__(
        self,
        directory: Path,
        snapshot: Callable[[bool], bytes],
        clock: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]],
        interval_s: float = INTERVAL_S,
        *,
        log: RequestLog,
    ) -> None:
        self._directory = directory
        self._target = directory / NAME
        # Unique to this writer, so one can never replace the target with another's file.
        self._temporary = directory / f".{NAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        self._snapshot = snapshot
        self._clock = clock
        self._sleep = sleep
        self._interval_s = interval_s
        self._log = log
        self._lock_fd: int | None = None
        self._locked_out = False  # another process holds the lock: nothing until a restart
        self._running: threading.Event | None = None  # set when the last write's thread ends
        self._closed = False
        self._release_guard = threading.Lock()  # close() against the end of a write's thread
        self._warned_at = -math.inf

    async def run(self) -> None:
        while True:
            started = self._clock()
            await self.write(up=True)
            if self._locked_out:
                return
            # From one start to the next; a write that overruns is followed at once.
            await self._sleep(max(0.0, started + self._interval_s - self._clock()))

    async def close(self, timeout_s: float) -> None:
        """One last write with `up` 0 and the release of the lock, waited for at most
        `timeout_s` together. A write's thread that still runs releases the lock when it ends.
        The last write is skipped if an earlier one still runs, so an old `up` 1 never replaces
        a newer file."""
        deadline = anyio.current_time() + timeout_s
        try:
            if not self._busy():
                with anyio.CancelScope(deadline=deadline):
                    await self.write(up=False)
        finally:  # also when the caller is cancelled
            with anyio.CancelScope(deadline=deadline):
                await self._release_in_thread()

    async def _release_in_thread(self) -> None:
        """Release the lock in a thread: closing a file on a stalled disk can block."""
        with self._release_guard:
            self._closed = True
            fd = None if self._busy() else self._take_fd()
        if fd is None:
            return
        loop = asyncio.get_running_loop()
        done = anyio.Event()

        def release() -> None:
            with contextlib.suppress(OSError):  # nothing to do, and `done` must still be set
                os.close(fd)
            with contextlib.suppress(RuntimeError):  # the loop has closed
                loop.call_soon_threadsafe(done.set)

        try:
            threading.Thread(target=release, name="seriatim-metrics", daemon=True).start()
        except RuntimeError:  # no thread: the process's exit releases it, and nothing blocks
            return
        await done.wait()

    def _take_fd(self) -> int | None:
        """The lock's descriptor, for the one caller that is to close it."""
        fd, self._lock_fd = self._lock_fd, None
        return fd

    def _busy(self) -> bool:
        return self._running is not None and not self._running.is_set()

    async def write(self, *, up: bool) -> None:
        """One write. It never raises for a failed one."""
        if self._busy() or self._locked_out:
            return
        try:
            error = await self._in_thread(self._snapshot(up))
        except Exception as exc:  # the snapshot, the render, or no thread
            error = exc
        with contextlib.suppress(Exception):  # a line that can't be written stops nothing
            if self._locked_out:
                self._log.event(
                    "metrics",
                    level="ERROR",
                    file=str(self._target),
                    error="another process writes this file; none is written until restart",
                )
            elif error is not None and self._clock() - self._warned_at >= WARN_EVERY_S:
                self._warned_at = self._clock()
                self._log.event(
                    "metrics",
                    level="WARNING",
                    file=str(self._target),
                    error=f"{type(error).__name__}: {error}",
                )

    async def _in_thread(self, data: bytes) -> Exception | None:
        loop = asyncio.get_running_loop()
        finished = threading.Event()
        done = anyio.Event()
        failed: list[Exception] = []

        def work() -> None:
            try:
                self._write_file(data)
            except Exception as exc:
                failed.append(exc)
            finally:
                with self._release_guard:
                    finished.set()
                    fd = self._take_fd() if self._closed else None
                if fd is not None:  # outside the guard, which the event loop takes
                    with contextlib.suppress(OSError):  # as at shutdown: nothing to do
                        os.close(fd)
                with contextlib.suppress(RuntimeError):  # the loop has closed
                    loop.call_soon_threadsafe(done.set)

        threading.Thread(target=work, name="seriatim-metrics", daemon=True).start()
        self._running = finished
        await done.wait()
        return failed[0] if failed else None

    def _take_lock(self) -> bool:
        """The lock, and the temporary files an earlier sidecar left removed. False if another
        process holds it; any other failure raises, and the next write tries again."""
        fd = _open_lock(self._directory / LOCK_NAME)
        try:
            _lock(fd)
        except OSError as e:
            os.close(fd)
            if not _held(e):
                raise
            self._locked_out = True
            return False
        self._lock_fd = fd
        for leftover in self._directory.glob(f".{NAME}.*.tmp"):
            with contextlib.suppress(OSError):  # one that won't go doesn't stop the writes
                leftover.unlink()
        return True

    def _holds_lock(self) -> bool:
        """Whether the lock held is still on the lock file at the directory's path. It isn't
        once the directory or that file has been replaced."""
        assert self._lock_fd is not None
        fd = _open_lock(self._directory / LOCK_NAME)
        try:
            return os.path.samestat(os.fstat(fd), os.fstat(self._lock_fd))
        finally:
            os.close(fd)

    def _write_file(self, data: bytes) -> None:
        if self._lock_fd is not None and not self._holds_lock():
            stale = self._take_fd()
            assert stale is not None
            with contextlib.suppress(OSError):
                os.close(stale)
        if self._lock_fd is None and not self._take_lock():
            return
        temporary = self._temporary
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        temporary.unlink(missing_ok=True)  # one a failed write couldn't remove
        fd = os.open(temporary, flags, 0o644)
        try:
            try:
                if sys.platform != "win32":  # whatever the umask
                    os.fchmod(fd, 0o644)
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    if not written:  # trying again at once could spin forever
                        raise OSError("a write made no progress")
                    view = view[written:]
            finally:
                os.close(fd)
            # Checked with the temporary file in place: a directory replaced after this
            # doesn't hold that name, so the replace fails instead of publishing there.
            if not self._holds_lock():
                raise OSError("the directory was replaced during the write")
            _replace(temporary, self._target)
        except BaseException:  # or one full disk would block every later write
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise
