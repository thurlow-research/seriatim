"""Capacity reporting (TD-slice-4b §2.1; SPEC REQ-16).

- the report: `Measured`, what a probe returns, `Device`, one NVIDIA device, `Context`, the
  three settings every report carries, and `report`, the contract's `Capacity` document;
- `Host`: the one interface every probe reads the machine through, with its answers `Ran`,
  `Tree`, `Metal`, `Found`, `SysctlMissing` and `SysctlFailed`. `host.RealHost` is the
  machine; `RecordingHost` records what a host answers, and `ReplayHost` answers from a
  recording (`load_recording`, Appendix A), so a fixture can stand in for the machine;
- `select`: which probe runs (Q2), with the probes passed in (`nvidia.probe` and
  `apple.probe`, which import this module), and `measurement`, the sampler's `measure`: a
  host for each measurement, the probe `select` reads from it, run to the deadline;
- `CapacitySampler`: the measurement on demand, one at a time, in a daemon thread of its
  own, cached for 5 s, bounded by `timeout_s + GRACE_S`, and its log lines (Q5, Q6, Q17).

It imports the standard library, `anyio` (the sampler's event) and, of the package,
`probe_raw` alone: `app.RequestLog` is named in annotations, so this module never imports
`app`, and `psutil` is imported by `host` alone.
"""

from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

import anyio

from seriatim_node.probe_raw import APPS, INVENTORY, basename

if TYPE_CHECKING:  # app.py imports this module
    from seriatim_node.app import RequestLog

Source = Literal["nvidia-smi", "apple-metal", "none", "unavailable"]
MIB = 1_048_576  # nvidia-smi and the wired limit give MiB (REQ-16); the only size constant
COMMAND_TIMEOUT_S = 2.0  # REQ-16's 2 s, for each command, inside the deadline (Q3)
KILL_WAIT_S = 1.0  # after a kill, the whole wait for the reader and the child (§2.4)
GRACE_S = KILL_WAIT_S + 0.5  # a cut command's wait, and the probe's own work (§2.1)
MAX_AGE_S = 5.0  # REQ-16's cache

TIMED_OUT = "capacity probe timed out"
NVIDIA_NOT_FOUND = "nvidia-smi not found"


def probe_failed(exc: BaseException) -> str:
    """The error of a probe that raised: its type only (§2.8)."""
    return f"capacity probe failed: {type(exc).__name__}"


# --- The report -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Device:
    """One row of `Capacity.devices`; NVIDIA only."""

    index: int
    uuid: str
    name: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    ollama_used_bytes: int | None
    usable_bytes: int
    basis: Literal["free_plus_ollama", "free_plus_ps", "free_only"]

    @property
    def other_used_bytes(self) -> int | None:
        """Other programs' memory on the device (TD-slice-4c §2.5, #134): what is used less
        Ollama's share, floored at 0; None where Ollama's share is unknown."""
        if self.ollama_used_bytes is None:
            return None
        return max(0, self.used_bytes - self.ollama_used_bytes)


@dataclass(frozen=True)
class Measured:
    """What a probe returns; the sampler adds the settings and `measured_at`."""

    source: Source
    usable_bytes: int | None = None
    basis: str | None = None
    devices: tuple[Device, ...] = ()
    transition: bool = False
    error: str | None = None  # set for `unavailable` only
    warnings: tuple[str, ...] = ()
    total_bytes: int | None = None  # apple-metal only
    wired_limit_mb: int | None = None  # apple-metal only
    memory_pressure: str | None = None  # apple-metal only
    pressure_error: str | None = None
    at: float | None = None  # wall time of the reported figures (NVIDIA: inventory B's)
    unexpected_names: tuple[tuple[int, str], ...] = ()  # (PID, name) for the log, Q20; the
    # sampler logs the name's basename only, whatever the probe passes


def unavailable(error: str) -> Measured:
    """`unavailable`, one shape on every platform: no figures, no devices, the fixed error."""
    return Measured("unavailable", error=error)


@dataclass(frozen=True)
class Context:
    """REQ-16's three settings, in every report; None when unset."""

    default_num_ctx: int | None = None
    kv_cache_type: str | None = None
    flash_attention: bool | None = None


def report(m: Measured, context: Context, measured_at: str) -> dict[str, object]:
    """The `Capacity` document. A key whose branch the contract doesn't name is left out:
    `transition` unless true, `warnings` unless any, the Apple fields unless `apple-metal`,
    `pressure_error` and `error` unless set."""
    doc: dict[str, object] = {
        "source": m.source,
        "usable_bytes": m.usable_bytes,
        "basis": m.basis,
    }
    if m.transition:
        doc["transition"] = True
    doc["devices"] = [
        {
            "index": d.index,
            "uuid": d.uuid,
            "name": d.name,
            "total_bytes": d.total_bytes,
            "used_bytes": d.used_bytes,
            "free_bytes": d.free_bytes,
            "ollama_used_bytes": d.ollama_used_bytes,
            "other_used_bytes": d.other_used_bytes,
            "usable_bytes": d.usable_bytes,
            "basis": d.basis,
        }
        for d in m.devices
    ]
    if m.source == "apple-metal":
        doc["total_bytes"] = m.total_bytes
        doc["wired_limit_mb"] = m.wired_limit_mb
        doc["memory_pressure"] = m.memory_pressure
        if m.pressure_error is not None:
            doc["pressure_error"] = m.pressure_error
    doc["default_num_ctx"] = context.default_num_ctx
    doc["kv_cache_type"] = context.kv_cache_type
    doc["flash_attention"] = context.flash_attention
    doc["measured_at"] = measured_at
    if m.error is not None:
        doc["error"] = m.error
    if m.warnings:
        doc["warnings"] = list(m.warnings)
    return doc


NO_PROBE = "no capacity probe on this node"


def gpu_view(doc: dict[str, object]) -> tuple[dict[str, object] | None, str | None]:
    """`online`'s `gpu` and `gpu_error` from a `Capacity` document (TD-slice-4c §2.5, #134):
    per device `{index, other_used_bytes, total_bytes}` and the sample's `measured_at`. Apple
    reports no device rows (REQ-16), so its `devices` is empty. A failed probe (`unavailable`)
    gives `(None, its error)`, and a node with no capacity probe (`none`) `(None, NO_PROBE)`."""
    source = doc["source"]
    if source == "unavailable":
        return None, str(doc["error"])  # `unavailable` always carries its error
    if source == "none":
        return None, NO_PROBE
    rows = doc["devices"]
    assert isinstance(rows, list)
    devices = [
        {
            "index": d["index"],
            "other_used_bytes": d["other_used_bytes"],
            "total_bytes": d["total_bytes"],
        }
        for d in rows
    ]
    return {"devices": devices, "measured_at": doc["measured_at"]}, None


def over_share(gpu: dict[str, object] | None, share: float) -> list[dict[str, object]]:
    """The devices of `gpu` whose `other_used_bytes` is above `share` of their `total_bytes`
    (TD-slice-4c §2.5's warning); none where the figure is null. The share is compared as the
    shortest decimal for its float (`Fraction(str(share))`), in exact arithmetic: a float product
    such as `0.575 * total` can land below an exact tie and warn at equality."""
    if gpu is None:
        return []
    rows = gpu["devices"]
    assert isinstance(rows, list)
    cut = Fraction(str(share))
    return [
        d
        for d in rows
        if d["other_used_bytes"] is not None and d["other_used_bytes"] > cut * d["total_bytes"]
    ]


def rfc3339(wall: float) -> str:
    """A wall-clock time in RFC 3339 UTC with milliseconds, as `status.rfc3339`, which this
    module can't import (`status` imports `app`)."""
    ms = round(wall * 1000)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000))
    return f"{stamp}.{ms % 1000:03d}Z"


# --- The Host interface (REQ-16, "pluggable probes") ----------------------------------------------


@dataclass(frozen=True)
class Ran:
    """A command's result (§2.4)."""

    exit_code: int | None  # None: timed out (and killed), or refused
    stdout: str
    overflow: bool = False  # stdout passed OUTPUT_CAP: killed, and the output is malformed
    refused: bool = False  # not started: an abandoned child still lives; exit_code None


@dataclass(frozen=True)
class Tree:
    """The Ollama service's process tree: PIDs only (Q20)."""

    pids: frozenset[int]
    error: str | None  # set when the tree couldn't be read: attribution is unavailable
    warnings: tuple[str, ...] = ()  # the tree is read, but less than whole (cgroup v1)


@dataclass(frozen=True)
class Metal:
    has_unified_memory: bool
    recommended_max_working_set: int


FoundReason = Literal["default", "only match", "no match", "several match", "not supported"]
FOUND_REASONS: tuple[FoundReason, ...] = (
    "default",
    "only match",
    "no match",
    "several match",
    "not supported",
)


@dataclass(frozen=True)
class Found:
    """Which service runs Ollama; read by the capture tool, never by a probe (§2.4)."""

    service: str | None  # None: not found
    reason: FoundReason


@dataclass(frozen=True)
class SysctlMissing:
    """An unknown OID (`ENOENT`)."""


@dataclass(frozen=True)
class SysctlFailed:
    """Any other failed `sysctl` read, and every read off macOS."""


Sysctl = int | SysctlMissing | SysctlFailed
PsRead = tuple[list[Any] | None, str | None]  # `status.loaded_models`'s result


class Host(Protocol):
    """How a probe reads the machine (§2.1). Every method answers; none raises for an
    expected failure, which is in its answer."""

    platform: str  # sys.platform, or the recording's

    def which(self, name: str) -> str | None: ...  # an absolute path on PATH, or None

    def run(self, argv: Sequence[str], timeout_s: float) -> Ran: ...  # argv[0] from which

    def api_ps(self, timeout_s: float) -> PsRead: ...  # Ollama's /api/ps, read now

    def service_tree(self, service: str, timeout_s: float) -> Tree: ...

    def find_ollama_service(self, default: str) -> Found: ...  # the capture tool's only

    def sysctl(self, name: str) -> Sysctl: ...

    def metal(self) -> Metal | None: ...  # None: Metal can't be read


# --- Recording and replay -------------------------------------------------------------------------

ATTEMPT_CALLS = ("inventory_a", "apps", "service_tree", "api_ps", "inventory_b")
RAN_KEYS = frozenset({"exit_code", "stdout", "overflow", "refused"})
ONCE_KINDS = frozenset({"which", "sysctl", "metal", "find_ollama_service"})


class ReplayError(Exception):
    """A malformed recording, or a call the recording has no answer for, or one out of §2.2's
    order. The sampler reports it as `capacity probe failed: ReplayError`."""


@dataclass(frozen=True)
class Attempt:
    """One NVIDIA attempt's five calls, in §2.2's order."""

    inventory_a: Ran
    apps: Ran
    service_tree: Tree
    api_ps: PsRead
    inventory_b: Ran


@dataclass(frozen=True)
class Recording:
    """What a host answered (Appendix A): the platform, the settings in force, the `once`
    calls by key, and the attempts. `metal` is recorded when `metal_recorded`; `found` when
    it is not None."""

    platform: str
    cuda_visible_devices: str | None
    cuda_device_order: str | None
    ollama_service: str
    which: Mapping[str, str | None] = field(default_factory=dict)
    sysctl: Mapping[str, Sysctl] = field(default_factory=dict)
    metal_recorded: bool = False
    metal: Metal | None = None
    found: Found | None = None
    attempts: tuple[Attempt, ...] = ()


def _query(argv: Sequence[str]) -> str:
    """A run's name by its query, argv's second element: `inventory` or `apps`."""
    query = argv[1] if len(argv) > 1 else None
    if query == INVENTORY[1]:
        return "inventory"
    if query == APPS[1]:
        return "apps"
    raise ReplayError("a run of a command no recording holds")


class _Attempts:
    """The position in the attempts: which attempt, and how many of its calls were made."""

    def __init__(self) -> None:
        self.index = 0
        self.made = 0

    def due(self, kind: str) -> str:
        """`kind` is `inventory`, or a call's name; returns the name of the call due, moving
        nothing. Raises `ReplayError` for a call out of §2.2's order."""
        name = ATTEMPT_CALLS[self.made]
        if kind != name and not (kind == "inventory" and name.startswith("inventory")):
            raise ReplayError(f"{kind} called where {name} was due")
        return name

    def advance(self) -> None:
        """Past the call due: only a call that is answered moves the position."""
        self.made += 1
        if self.made == len(ATTEMPT_CALLS):
            self.index += 1
            self.made = 0


class RecordingHost:
    """Wraps a `Host`, passing every call through and recording its answer under its kind
    (§2.1). `recording()` gives what was recorded."""

    def __init__(self, host: Host) -> None:
        self._host = host
        self.platform = host.platform
        self._which: dict[str, str | None] = {}
        self._sysctl: dict[str, Sysctl] = {}
        self._metal_recorded = False
        self._metal: Metal | None = None
        self._found: Found | None = None
        self._position = _Attempts()
        self._current: dict[str, Any] = {}
        self._attempts: list[Attempt] = []

    def which(self, name: str) -> str | None:
        self._which[name] = self._host.which(name)
        return self._which[name]

    def sysctl(self, name: str) -> Sysctl:
        self._sysctl[name] = self._host.sysctl(name)
        return self._sysctl[name]

    def metal(self) -> Metal | None:
        self._metal = self._host.metal()
        self._metal_recorded = True
        return self._metal

    def find_ollama_service(self, default: str) -> Found:
        self._found = self._host.find_ollama_service(default)
        return self._found

    def _record(self, name: str, answer: Any) -> None:
        self._position.advance()
        self._current[name] = answer
        if name == ATTEMPT_CALLS[-1]:
            self._attempts.append(Attempt(**self._current))
            self._current = {}

    # Each checks the query and the order before the call: a command no recording holds, or
    # a call out of §2.2's order, is refused without running or reading anything.

    def run(self, argv: Sequence[str], timeout_s: float) -> Ran:
        name = self._position.due(_query(argv))
        ran = self._host.run(argv, timeout_s)
        self._record(name, ran)
        return ran

    def service_tree(self, service: str, timeout_s: float) -> Tree:
        name = self._position.due("service_tree")
        tree = self._host.service_tree(service, timeout_s)
        self._record(name, tree)
        return tree

    def api_ps(self, timeout_s: float) -> PsRead:
        name = self._position.due("api_ps")
        read = self._host.api_ps(timeout_s)
        self._record(name, read)
        return read

    def recording(
        self, cuda_visible_devices: str | None, cuda_device_order: str | None, ollama_service: str
    ) -> Recording:
        """What was recorded, with the settings in force. Raises `ReplayError` if an attempt
        was left incomplete."""
        if self._current:
            raise ReplayError("an attempt was left incomplete")
        return Recording(
            platform=self.platform,
            cuda_visible_devices=cuda_visible_devices,
            cuda_device_order=cuda_device_order,
            ollama_service=ollama_service,
            which=dict(self._which),
            sysctl=dict(self._sysctl),
            metal_recorded=self._metal_recorded,
            metal=self._metal,
            found=self._found,
            attempts=tuple(self._attempts),
        )


class ReplayHost:
    """Answers each call from a recording (§2.1): a `once` call from its key, and the calls of
    the *k*-th attempt from the *k*-th recorded attempt, in §2.2's order. A call the
    recording has no answer for, or one out of order, raises `ReplayError`. A replayed
    timeout returns at once. Single use: each measurement replays from the start, with a
    new `ReplayHost`. `calls` lists the calls made, by kind, for the tests."""

    def __init__(self, recording: Recording) -> None:
        self._recording = recording
        self.platform = recording.platform
        self._position = _Attempts()
        self.calls: list[str] = []

    @property
    def attempts_used(self) -> int:
        """How many recorded attempts the replay reached (M15)."""
        return self._position.index + (1 if self._position.made else 0)

    def which(self, name: str) -> str | None:
        self.calls.append("which")
        if name not in self._recording.which:
            raise ReplayError("which: no recorded answer")
        return self._recording.which[name]

    def sysctl(self, name: str) -> Sysctl:
        self.calls.append("sysctl")
        if name not in self._recording.sysctl:
            raise ReplayError("sysctl: no recorded answer")
        return self._recording.sysctl[name]

    def metal(self) -> Metal | None:
        self.calls.append("metal")
        if not self._recording.metal_recorded:
            raise ReplayError("metal: no recorded answer")
        return self._recording.metal

    def find_ollama_service(self, default: str) -> Found:
        self.calls.append("find_ollama_service")
        if self._recording.found is None:
            raise ReplayError("find_ollama_service: no recorded answer")
        return self._recording.found

    def _answer(self, kind: str) -> Any:
        """The recorded answer; the position moves only for a call that is answered."""
        name = self._position.due(kind)
        index = self._position.index
        if index >= len(self._recording.attempts):
            raise ReplayError("a call past the last recorded attempt")
        self._position.advance()
        self.calls.append(name)
        return getattr(self._recording.attempts[index], name)

    def run(self, argv: Sequence[str], timeout_s: float) -> Ran:
        ran: Ran = self._answer(_query(argv))
        return ran

    def service_tree(self, service: str, timeout_s: float) -> Tree:
        tree: Tree = self._answer("service_tree")
        return tree

    def api_ps(self, timeout_s: float) -> PsRead:
        read: PsRead = self._answer("api_ps")
        return read


# The recording's JSON (Appendix A), both ways. `_parse_*` raise ReplayError on anything else.


def _keys(doc: object, where: str, required: frozenset[str]) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise ReplayError(f"{where}: not an object")
    if set(doc) != required:
        raise ReplayError(f"{where}: keys are not {sorted(required)}")
    return doc


def _int(value: object, where: str) -> int:
    if type(value) is not int:
        raise ReplayError(f"{where}: not an integer")
    return value


def _str_or_none(value: object, where: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ReplayError(f"{where}: not a string or null")
    return value


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise ReplayError(f"{where}: not a boolean")
    return value


def _parse_ran(doc: object, where: str) -> Ran:
    d = _keys(doc, where, RAN_KEYS)
    code = d["exit_code"]
    stdout = d["stdout"]
    if not isinstance(stdout, str):
        raise ReplayError(f"{where}.stdout: not a string")
    return Ran(
        None if code is None else _int(code, f"{where}.exit_code"),
        stdout,
        overflow=_bool(d["overflow"], f"{where}.overflow"),
        refused=_bool(d["refused"], f"{where}.refused"),
    )


def _parse_tree(doc: object, where: str) -> Tree:
    d = _keys(doc, where, frozenset({"pids", "error", "warnings"}))
    pids, warnings = d["pids"], d["warnings"]
    if not isinstance(pids, list) or not isinstance(warnings, list):
        raise ReplayError(f"{where}: pids and warnings must be lists")
    if not all(isinstance(w, str) for w in warnings):
        raise ReplayError(f"{where}.warnings: not strings")
    return Tree(
        frozenset(_int(p, f"{where}.pids") for p in pids),
        _str_or_none(d["error"], f"{where}.error"),
        tuple(warnings),
    )


def _parse_ps(doc: object, where: str) -> PsRead:
    d = _keys(doc, where, frozenset({"models", "error"}))
    models = d["models"]
    if models is not None and not (
        isinstance(models, list) and all(isinstance(m, dict) for m in models)
    ):
        raise ReplayError(f"{where}.models: not a list of objects or null")
    return models, _str_or_none(d["error"], f"{where}.error")


def _parse_sysctl(value: object, where: str) -> Sysctl:
    """An integer, `{"missing": true}` or `{"failed": true}`: `true` itself, not 1 or 1.0,
    which compare equal to it."""
    if isinstance(value, dict) and len(value) == 1:
        if value.get("missing") is True:
            return SysctlMissing()
        if value.get("failed") is True:
            return SysctlFailed()
    return _int(value, where)


def _parse_once(doc: object) -> dict[str, Any]:
    if not isinstance(doc, dict) or not set(doc) <= ONCE_KINDS:
        raise ReplayError(f"once: an object with keys among {sorted(ONCE_KINDS)}")
    out: dict[str, Any] = {}
    which = doc.get("which", {})
    if not isinstance(which, dict):
        raise ReplayError("once.which: not an object")
    out["which"] = {k: _str_or_none(v, f"once.which.{k}") for k, v in which.items()}
    sysctl = doc.get("sysctl", {})
    if not isinstance(sysctl, dict):
        raise ReplayError("once.sysctl: not an object")
    out["sysctl"] = {k: _parse_sysctl(v, f"once.sysctl.{k}") for k, v in sysctl.items()}
    if "metal" in doc:
        out["metal_recorded"] = True
        metal = doc["metal"]
        if metal is not None:
            m = _keys(
                metal,
                "once.metal",
                frozenset({"has_unified_memory", "recommended_max_working_set"}),
            )
            out["metal"] = Metal(
                _bool(m["has_unified_memory"], "once.metal.has_unified_memory"),
                _int(m["recommended_max_working_set"], "once.metal.recommended_max_working_set"),
            )
    if "find_ollama_service" in doc:
        f = _keys(
            doc["find_ollama_service"], "once.find_ollama_service", frozenset({"service", "reason"})
        )
        reason = f["reason"]
        if reason not in FOUND_REASONS:
            raise ReplayError("once.find_ollama_service.reason: not a known reason")
        out["found"] = Found(_str_or_none(f["service"], "once.find_ollama_service.service"), reason)
    return out


def parse_recording(doc: object) -> Recording:
    """A recording from its JSON (Appendix A), strictly: any other shape is a `ReplayError`."""
    top = _keys(doc, "recording", frozenset({"platform", "settings", "once", "attempts"}))
    platform = top["platform"]
    if not isinstance(platform, str):
        raise ReplayError("platform: not a string")
    s = _keys(
        top["settings"],
        "settings",
        frozenset({"cuda_visible_devices", "cuda_device_order", "ollama_service"}),
    )
    service = s["ollama_service"]
    if not isinstance(service, str):
        raise ReplayError("settings.ollama_service: not a string")
    attempts = top["attempts"]
    if not isinstance(attempts, list):
        raise ReplayError("attempts: not a list")
    parsed = []
    for i, a in enumerate(attempts):
        d = _keys(a, f"attempts[{i}]", frozenset(ATTEMPT_CALLS))
        parsed.append(
            Attempt(
                inventory_a=_parse_ran(d["inventory_a"], f"attempts[{i}].inventory_a"),
                apps=_parse_ran(d["apps"], f"attempts[{i}].apps"),
                service_tree=_parse_tree(d["service_tree"], f"attempts[{i}].service_tree"),
                api_ps=_parse_ps(d["api_ps"], f"attempts[{i}].api_ps"),
                inventory_b=_parse_ran(d["inventory_b"], f"attempts[{i}].inventory_b"),
            )
        )
    return Recording(
        platform=platform,
        cuda_visible_devices=_str_or_none(
            s["cuda_visible_devices"], "settings.cuda_visible_devices"
        ),
        cuda_device_order=_str_or_none(s["cuda_device_order"], "settings.cuda_device_order"),
        ollama_service=service,
        attempts=tuple(parsed),
        **_parse_once(top["once"]),
    )


def load_recording(path: Path) -> Recording:
    """A recording from a file, strictly: an unreadable or malformed file is a
    `ReplayError`."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as e:  # RecursionError: nested too deep
        raise ReplayError(f"the recording can't be read ({type(e).__name__})") from None
    return parse_recording(doc)


def _ran_json(r: Ran) -> dict[str, object]:
    return {
        "exit_code": r.exit_code,
        "overflow": r.overflow,
        "refused": r.refused,
        "stdout": r.stdout,
    }


def _sysctl_json(v: Sysctl) -> object:
    if isinstance(v, SysctlMissing):
        return {"missing": True}
    if isinstance(v, SysctlFailed):
        return {"failed": True}
    return v


def recording_json(r: Recording) -> dict[str, object]:
    """A recording's JSON (Appendix A), as `parse_recording` reads it."""
    once: dict[str, object] = {}
    if r.which:
        once["which"] = dict(r.which)
    if r.sysctl:
        once["sysctl"] = {k: _sysctl_json(v) for k, v in r.sysctl.items()}
    if r.metal_recorded:
        once["metal"] = (
            None
            if r.metal is None
            else {
                "has_unified_memory": r.metal.has_unified_memory,
                "recommended_max_working_set": r.metal.recommended_max_working_set,
            }
        )
    if r.found is not None:
        once["find_ollama_service"] = {"service": r.found.service, "reason": r.found.reason}
    return {
        "platform": r.platform,
        "settings": {
            "cuda_visible_devices": r.cuda_visible_devices,
            "cuda_device_order": r.cuda_device_order,
            "ollama_service": r.ollama_service,
        },
        "once": once,
        "attempts": [
            {
                "inventory_a": _ran_json(a.inventory_a),
                "apps": _ran_json(a.apps),
                "service_tree": {
                    "pids": sorted(a.service_tree.pids),
                    "error": a.service_tree.error,
                    "warnings": list(a.service_tree.warnings),
                },
                "api_ps": {"models": a.api_ps[0], "error": a.api_ps[1]},
                "inventory_b": _ran_json(a.inventory_b),
            }
            for a in r.attempts
        ],
    }


# --- Which probe runs (Q2) ------------------------------------------------------------------------

ProbeChoice = Literal["auto", "nvidia-smi", "apple-metal", "none", "cpu-only"]
Probe = Callable[[Host, float], Measured]  # (host, deadline)
NvidiaProbe = Callable[[Host, str, float], Measured]  # (host, nvidia-smi's path, deadline)


def no_gpu(host: Host, deadline: float) -> Measured:
    """`source: none`, with no call."""
    return Measured("none")


def select(host: Host, choice: ProbeChoice, *, nvidia: NvidiaProbe, apple: Probe) -> Probe:
    """The probe for this measurement (Q2), read from `host` at each measurement. `auto`: on
    `darwin` the Apple probe, elsewhere the NVIDIA probe when `nvidia-smi` is on PATH, else
    `none`. A pinned probe always runs, and a pinned NVIDIA probe without `nvidia-smi` is
    `unavailable`, never `none`. `cpu-only` (#313) reports as `none` does: it differs only
    in the hand-off, where it declares that the node has no GPU. The probes are passed in:
    each imports this module."""
    if choice in ("none", "cpu-only"):
        return no_gpu
    if choice == "apple-metal" or (choice == "auto" and host.platform == "darwin"):
        return apple
    path = host.which("nvidia-smi")
    if path is None:
        if choice == "nvidia-smi":
            return lambda h, d: unavailable(NVIDIA_NOT_FOUND)
        return no_gpu
    return lambda h, d: nvidia(h, path, d)


def measurement(
    new_host: Callable[[], Host], choice: ProbeChoice, *, nvidia: NvidiaProbe, apple: Probe
) -> Callable[[float], Measured]:
    """The sampler's `measure` (§2.1, §2.5): at each measurement, `new_host()` (the one
    `RealHost`, whose abandoned child outlives a measurement, or a new `ReplayHost`, which
    serves one measurement from the start), the probe `select` reads from it, and that probe
    run to the deadline. Whatever it raises is the sampler's `capacity probe failed`."""

    def measure(deadline: float) -> Measured:
        host = new_host()
        return select(host, choice, nvidia=nvidia, apple=apple)(host, deadline)

    return measure


# --- The sampler (REQ-16, "Freshness"; Q5, Q6) ----------------------------------------------------


@dataclass
class _Run:
    """One measurement: its waiters' event, the instant they give up, the document they get,
    and a flag its thread sets when it ends, which holds even if the loop has closed and the
    hand-back never runs."""

    give_up: float
    number: int = 0  # 1, 2, 3, … in the order `_start` begins them (TD-slice-4c §2.5)
    doc: dict[str, object] | None = None  # its sample, or its `TIMED_OUT`: never another's
    timed_out: bool = False  # given up on (`_give_up`)
    done: anyio.Event = field(default_factory=anyio.Event)
    finished: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class _Logged:
    """What the `capacity` line compares with the previous measurement's (§2.8)."""

    source: str
    basis: str | None
    error: str | None
    transition: bool
    warnings: frozenset[str]


class CapacitySampler:
    """The capacity report on demand (§2.1): cached for `max_age_s` on the monotonic `clock`,
    one measurement at a time, each in a daemon thread of its own and bounded by
    `timeout_s + GRACE_S`. A late result is dropped; a thread still held answers
    `capacity probe timed out` at once and starts no other. `measure` is given its deadline
    on `clock` and never needs to catch: an exception is `capacity probe failed: <type>`."""

    def __init__(
        self,
        measure: Callable[[float], Measured],
        context: Context,
        log: RequestLog,
        *,
        timeout_s: float,
        max_age_s: float = MAX_AGE_S,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self._measure = measure
        self._context = context
        self._log = log
        self._timeout_s = timeout_s
        self._max_age_s = max_age_s
        self._clock = clock
        self._wall = wall
        self._cached: dict[str, object] | None = None
        self._cached_at = -math.inf
        self._cached_number = 0  # the measurement behind `_cached`; 0: none produced it
        self._number = 0  # the last measurement's number
        self._running: _Run | None = None  # the measurement waiters join
        self._held: _Run | None = None  # given up on, its thread still running
        self._previous: _Logged | None = None
        self._named: set[int] = set()  # PIDs whose unexpected name was logged

    def last(self) -> dict[str, object] | None:
        """The last report, whatever its age; never measures (Q5)."""
        return self._cached

    async def get(self) -> dict[str, object]:
        """The `Capacity` document: the cached one while at most `max_age_s` old, else the
        running measurement's, else a new measurement's."""
        now = self._clock()
        if self._cached is not None and now - self._cached_at <= self._max_age_s:
            return self._cached
        run = self._running
        if run is not None and now >= run.give_up:
            return self._give_up(run)  # its only waiter went: nothing recorded the timeout
        if run is None:
            return await self._new(now)
        return await self._join(run)

    async def fresh(self) -> dict[str, object]:
        """The `Capacity` document of a measurement that started after this call (TD-slice-4c
        §2.5, #134); a measurement is eligible by when it started, whether it is cached or
        running. A cached document from a measurement started after the call is returned
        (one may finish while this call awaits an earlier one); a cached document from
        before the call never is. A running measurement started after the call is joined;
        one started before is awaited within its give-up instant, so only one probe thread
        runs at a time, and then the rules are tried again, starting a new measurement if
        none is eligible. A measurement given up on, or a thread still held, gives
        `capacity probe timed out`. The wait is at most two of `timeout_s + GRACE_S`."""
        n = self._number  # on the one loop: a measurement numbered above began after this
        while True:
            if self._cached is not None and self._cached_number > n:
                return self._cached
            run = self._running
            if run is not None and self._clock() >= run.give_up:
                return self._give_up(run)
            if run is not None and run.number > n:
                return await self._join(run)
            if run is not None:  # begun before the call: await it, then try again
                await self._wait(run)
                if self._running is run:
                    return self._give_up(run)
                if run.timed_out:  # given up on, by another call or a late hand-back
                    assert run.doc is not None
                    return run.doc
                continue
            return await self._new(self._clock())

    async def _new(self, now: float) -> dict[str, object]:
        """No measurement runs: a held thread's `TIMED_OUT`, or a new measurement's document."""
        if self._held is not None and self._held.finished.is_set():
            self._held = None  # it ended, though its hand-back never ran (a closed loop)
        if self._held is not None:  # no second thread while one is held
            return self._store(unavailable(TIMED_OUT), None)
        started = self._start(now)
        if isinstance(started, Exception):  # no thread: a failed measurement
            return self._store(unavailable(probe_failed(started)), type(started).__name__)
        return await self._join(started)

    async def _wait(self, run: _Run) -> None:
        """Until `run` ends or its give-up instant passes."""
        with anyio.move_on_after(max(0.0, run.give_up - self._clock())):
            await run.done.wait()

    async def _join(self, run: _Run) -> dict[str, object]:
        """`run`'s document, or `TIMED_OUT` if it passes its give-up instant first."""
        await self._wait(run)
        if self._running is run:
            return self._give_up(run)
        assert run.doc is not None  # set by `_finish` or `_give_up` before `done`
        return run.doc  # its own: a later `_store` may have replaced the cache since

    def _start(self, now: float) -> _Run | Exception:
        """A measurement in a thread of its own; the exception if no thread could start."""
        self._number += 1
        run = _Run(give_up=now + self._timeout_s + GRACE_S, number=self._number)
        loop = asyncio.get_running_loop()
        deadline = now + self._timeout_s
        measure = self._measure

        def work() -> None:
            raised: str | None = None
            try:
                m = measure(deadline)
            except BaseException as e:  # whatever ends the measurement, the run is finished
                m = unavailable(probe_failed(e))
                raised = type(e).__name__
            run.finished.set()
            try:  # queued, never awaited: a stopped loop would never run it (#164)
                loop.call_soon_threadsafe(self._finish, run, m, raised)
            except RuntimeError:  # the loop has closed: `finished` clears the held mark
                pass

        self._running = run
        try:
            threading.Thread(target=work, name="seriatim-capacity", daemon=True).start()
        except Exception as e:  # no thread, so nothing would ever finish the run
            self._running = None
            return e
        return run

    def _finish(self, run: _Run, m: Measured, raised: str | None) -> None:
        """On the loop: a measurement's result. Cached if its waiters still wait and their
        give-up instant hasn't passed; otherwise dropped, recording the timeout if no waiter
        did, and clearing the held mark (M14)."""
        try:
            if self._running is run and self._clock() < run.give_up:
                self._running = None
                self._store(m, raised, run.number, run)
            elif self._running is run:  # late, with no `get` since: given up on, then ended
                self._give_up(run)
                self._held = None
            elif self._held is run:
                self._held = None
        finally:
            run.done.set()

    def _give_up(self, run: _Run) -> dict[str, object]:
        self._running = None
        self._held = run
        try:
            return self._store(unavailable(TIMED_OUT), None, 0, run)
        finally:  # set with `run.doc`, before the log line: a timed-out run always has one
            run.timed_out = run.doc is not None

    def _store(
        self, m: Measured, raised: str | None, number: int = 0, run: _Run | None = None
    ) -> dict[str, object]:
        """Caches `m`'s document as measurement `number`'s; 0 for one no measurement produced
        (`TIMED_OUT`, a thread that could not start). It is also `run`'s, set before the log
        line, so its waiters get it even if logging raises."""
        doc = report(m, self._context, rfc3339(m.at if m.at is not None else self._wall()))
        if run is not None:
            run.doc = doc
        self._cached = doc
        self._cached_at = self._clock()
        self._cached_number = number
        self._write(m, raised)
        return doc

    def _write(self, m: Measured, raised: str | None) -> None:
        """The `capacity` line on a change (and for the first), or at `ERROR` whenever the
        probe raised; the name line once per PID (§2.8). No PID, path, name or UUID."""
        key = _Logged(m.source, m.basis, m.error, m.transition, frozenset(m.warnings))
        if raised is not None or key != self._previous:
            level = "INFO"
            if m.source == "unavailable" or m.transition:
                level = "WARNING"
            extra = {} if raised is None else {"exception": raised}
            self._log.event(
                "capacity",
                level="ERROR" if raised is not None else level,
                source=m.source,
                basis=m.basis,
                error=m.error,
                warnings=list(m.warnings),
                usable_bytes=m.usable_bytes,
                **extra,
            )
        self._previous = key
        for pid, name in m.unexpected_names:
            if pid not in self._named:
                self._named.add(pid)  # the basename taken here too: a path is never logged
                self._log.event("capacity_tree_name", level="INFO", basename=basename(name))
