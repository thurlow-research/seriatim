"""The capture tool, `seriatim-capture` (TD-slice-4b §2.7; Q13).

    seriatim-capture --out <file> [--attempts N] [--service NAME]
    python -m seriatim_node.capture --out <file> ...

It drives `host.RealHost` through a `capacity.RecordingHost` by a fixed raw-call script,
chosen by platform alone, with no probe logic: `which("nvidia-smi")`; then on `darwin`
`metal()` and four `sysctl`s; elsewhere, with `nvidia-smi` found, the service lookup and
`--attempts` whole NVIDIA samples; otherwise nothing more. It then sanitises the recording
(`sanitise`), checks the result (`check_sanitised`), and writes it only if the check finds
no problem. It prints the file and a summary of what the raw calls found, which may name the
real service and so is printed on the node only.

The sanitiser parses `nvidia-smi`'s output with `probe_raw`'s parsers and rewrites fields,
never free text: device names, UUIDs, bus ids, PIDs, other programs' process names, model
names, path directories and the service's name become fixed placeholders; a failed run's
output is dropped; memory figures are kept.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, TextIO

from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

from seriatim_node import status
from seriatim_node.capacity import (
    ATTEMPT_CALLS,
    COMMAND_TIMEOUT_S,
    FOUND_REASONS,
    ONCE_KINDS,
    RAN_KEYS,
    Attempt,
    Found,
    Host,
    Ran,
    Recording,
    RecordingHost,
    Sysctl,
    SysctlFailed,
    SysctlMissing,
    Tree,
    recording_json,
)
from seriatim_node.config import (
    CONFIG_VAR,
    DEFAULT_OLLAMA_URL,
    URL_VAR,
    ConfigError,
    _check_ollama_url,
    _read_file,
)
from seriatim_node.host import CGROUP_V1, NO_ANSWER, NOT_FOUND, NOT_SUPPORTED, UNREADABLE
from seriatim_node.probe_raw import (
    APPS,
    BLANKS,
    DEVICE_ORDERS,
    INDEX_ENTRY,
    INVENTORY,
    MIG_ENTRY,
    UUID_ENTRY,
    InventoryRow,
    Malformed,
    basename,
    check_service,
    default_service,
    is_ollama,
    lines,
    parse_apps,
    parse_inventory,
    parse_visible,
)

VISIBLE_VAR = "SERIATIM_NODE_CUDA_VISIBLE_DEVICES"
ORDER_VAR = "SERIATIM_NODE_CUDA_DEVICE_ORDER"
ATTEMPTS_DEFAULT = 8
ATTEMPTS_MAX = 32
APPLE_OIDS = (
    "hw.optional.arm64",
    "hw.memsize",
    "iogpu.wired_limit_mb",
    "kern.memorystatus_vm_pressure_level",
)

# The placeholders (§2.7).
SERVICE = "ollama-service"
UUID_TAIL = "00000000-0000-0000-0000-"  # then the device's position as 12 hex digits
FIRST_PID = 101
WINDOWS_DIR = "C:\\placeholder\\"
POSIX_DIR = "/placeholder/"
UNKNOWN_USED = "[N/A]"  # a bracketed `used_memory` that isn't plain words

_DRIVE = re.compile(r"[A-Za-z]:[\\/]")
_WORDS = re.compile(r"\[[A-Za-z][A-Za-z ]*\]")  # `[N/A]` aside, a driver's bracketed words
_PLACEHOLDER_UUID = re.compile(r"(GPU|MIG)-" + UUID_TAIL + "[0-9a-f]{12}")
_GPU_NAME = re.compile(r"gpu-(0|[1-9][0-9]*)")
_PROC_NAME = re.compile(r"proc-(0|[1-9][0-9]*)")
_MODEL_NAME = re.compile(r"model-(0|[1-9][0-9]*)")
_BUS = re.compile(r"00000000:([0-9a-f]{2,}):00\.0")
PLATFORMS = frozenset({"linux", "win32", "darwin"})  # the platforms the tool records
COMMANDS = frozenset({"nvidia-smi"})  # the names the script passes to `which`
_ANSWERED = re.compile(r"ollama answered [0-9]{3}")
TREE_ERRORS = frozenset({NOT_FOUND, UNREADABLE, NO_ANSWER, NOT_SUPPORTED})
PS_ERRORS = frozenset({status.OLLAMA_UNREACHABLE, status.PS_UNREADABLE, status.PS_TOO_LARGE})


class CaptureError(Exception):
    """The recording can't be sanitised: a successful run's output the parsers refuse. The
    message names the call, never the output."""


def failed(r: Ran) -> bool:
    """A run whose output no probe reads (§2.2): a non-zero exit, a timeout, an overflow or a
    refusal."""
    return r.exit_code != 0 or r.overflow or r.refused


# --- Sanitising (§2.7) ----------------------------------------------------------------------------


class _Maps:
    """One map per kind of field, across every call and the settings, so tree membership,
    bus-id order and each program's placeholder survive."""

    def __init__(self) -> None:
        self.uuids: dict[str, str] = {}
        self.buses: dict[str, str] = {}
        self.pids: dict[int, int] = {}
        self.procs: dict[str, str] = {}
        self.models: dict[str, str] = {}

    def uuid(self, original: str) -> str:
        key = original.lower()
        if key not in self.uuids:
            prefix = "MIG-" if key.startswith("mig-") else "GPU-"
            self.uuids[key] = f"{prefix}{UUID_TAIL}{len(self.uuids):012x}"
        return self.uuids[key]

    def gpu_name(self, original_uuid: str) -> str:
        return f"gpu-{int(self.uuid(original_uuid)[-12:], 16)}"

    def pid(self, original: int) -> int:
        return self.pids.setdefault(original, FIRST_PID + len(self.pids))

    def process(self, original: str) -> str:
        base = basename(original)
        if not is_ollama(base):
            base = self.procs.setdefault(base, f"proc-{len(self.procs)}")
        return path(original, base)

    def model(self, original: object) -> str:
        return self.models.setdefault(json.dumps(original), f"model-{len(self.models)}")


def path(original: str, base: str) -> str:
    """`base` under the fixed placeholder directory when `original` has directories:
    `C:\\placeholder\\` for a drive path, `/placeholder/` otherwise."""
    if basename(original) == original:
        return base
    return (WINDOWS_DIR if _DRIVE.match(original) else POSIX_DIR) + base


def _parsed(r: Ran, parse: Callable[[str], list[Any]], where: str) -> list[Any]:
    try:
        return parse(r.stdout)
    except Malformed:
        raise CaptureError(f"{where}: nvidia-smi's output can't be parsed") from None


def _inventory(r: Ran, rows: list[Any], maps: _Maps) -> Ran:
    out = [
        f"{row.index}, {maps.uuid(row.uuid)}, {maps.gpu_name(row.uuid)}, {row.total_mib}, "
        f"{row.used_mib}, {row.free_mib}, {maps.buses[row.bus_id.lower()]}\n"
        for row in rows
    ]
    return replace(r, stdout="".join(out))


def _apps(r: Ran, maps: _Maps) -> Ran:
    out = []
    for line in lines(r.stdout):  # as `parse_apps` splits them, so one line is one row
        (row,) = parse_apps(line)  # the whole output parsed already
        used = line.rsplit(",", 1)[1].strip(BLANKS)
        if row.used_mib is None and not _WORDS.fullmatch(used):
            used = UNKNOWN_USED
        out.append(
            f"{maps.uuid(row.gpu_uuid)}, {maps.pid(row.pid)}, "
            f"{maps.process(row.process_name)}, {used}\n"
        )
    return replace(r, stdout="".join(out))


def number(v: object) -> bool:
    """An integer or a finite float: `true` and `false` are not numbers, nor are NaN and the
    infinities, which Python's JSON reader accepts."""
    return type(v) is int or (type(v) is float and math.isfinite(v))


def _models(models: list[Any] | None, maps: _Maps) -> list[Any] | None:
    """Only `name`, `size` and `size_vram`; the name a placeholder, a figure kept only as a
    number (anything else becomes null, which the probe reads as it reads a non-number)."""
    if models is None:
        return None
    out = []
    for m in models:
        kept: dict[str, object] = {}
        if "name" in m:
            kept["name"] = maps.model(m["name"])
        for k in ("size", "size_vram"):
            if k in m:
                v = m[k]
                kept[k] = v if number(v) else None
        out.append(kept)
    return out


def _visible(value: str | None, maps: _Maps) -> str | None:
    if not value:
        return value
    return ",".join(
        maps.uuid(e) if UUID_ENTRY.fullmatch(e) or MIG_ENTRY.fullmatch(e) else e
        for e in value.split(",")
    )


def sanitise(rec: Recording) -> Recording:
    """The recording with every field of §2.7's list replaced. Raises `CaptureError` for a
    successful run's output that `probe_raw`'s parsers refuse."""
    maps = _Maps()
    inventories: dict[tuple[int, str], list[Any]] = {}
    for i, a in enumerate(rec.attempts):
        for call in ("inventory_a", "inventory_b"):
            r = getattr(a, call)
            if not failed(r):
                inventories[(i, call)] = _parsed(r, parse_inventory, f"attempts[{i}].{call}")
        if not failed(a.apps):
            _parsed(a.apps, parse_apps, f"attempts[{i}].apps")
    for rows in inventories.values():  # positions in index order, bus ids in their own
        for row in sorted(rows, key=lambda row: row.index):
            maps.uuid(row.uuid)
    buses = sorted({row.bus_id.lower() for rows in inventories.values() for row in rows})
    maps.buses = {b: f"00000000:{n:02x}:00.0" for n, b in enumerate(buses)}
    visible = _visible(rec.cuda_visible_devices, maps)

    attempts = []
    for i, a in enumerate(rec.attempts):
        ran = {}
        for call in ("inventory_a", "inventory_b"):
            r = getattr(a, call)
            ran[call] = (
                replace(r, stdout="") if failed(r) else _inventory(r, inventories[(i, call)], maps)
            )
        apps = replace(a.apps, stdout="") if failed(a.apps) else _apps(a.apps, maps)
        tree = Tree(
            frozenset(maps.pid(p) for p in sorted(a.service_tree.pids)),
            a.service_tree.error,
            a.service_tree.warnings,
        )
        attempts.append(
            Attempt(
                inventory_a=ran["inventory_a"],
                apps=apps,
                service_tree=tree,
                api_ps=(_models(a.api_ps[0], maps), a.api_ps[1]),
                inventory_b=ran["inventory_b"],
            )
        )
    found = rec.found
    if found is not None and found.service is not None:
        found = Found(SERVICE, found.reason)
    return replace(
        rec,
        cuda_visible_devices=visible,
        ollama_service=SERVICE,
        which={
            k: None if v is None else path(v, basename(v).lower()) for k, v in rec.which.items()
        },
        found=found,
        attempts=tuple(attempts),
    )


# --- Checking the sanitising (§2.7) ---------------------------------------------------------------


class _Check:
    """Collects one problem per field not in a sanitised form, naming the field."""

    def __init__(self) -> None:
        self.problems: list[str] = []
        self.pids: dict[int, str] = {}  # each PID, and the first field it was seen in
        self.buses: dict[int, str] = {}  # each bus id's rank, likewise

    def ranks(self, seen: dict[int, str], first: int, what: str) -> None:
        """Placeholders are numbered from `first` with no gap, so a real value put back is
        out of their range."""
        for value, where in seen.items():
            if not first <= value < first + len(seen):
                self.problem(where, f"{what} that is not a placeholder")

    def problem(self, where: str, what: str) -> None:
        self.problems.append(f"{where}: {what}")

    def keys(
        self, doc: object, where: str, allowed: frozenset[str], *, all_: bool = True
    ) -> dict[str, Any]:
        """`doc` as an object; a key outside `allowed`, or one of them missing when `all_`, is
        a problem. Returns the allowed keys' values."""
        if not isinstance(doc, dict):
            self.problem(where, "not an object")
            return {}
        for k in doc:
            if k not in allowed:
                self.problem(f"{where}.{k}", "a key outside the recording's shape")
        if all_:
            for k in sorted(allowed - set(doc)):
                self.problem(f"{where}.{k}", "missing")
        return {k: v for k, v in doc.items() if k in allowed}

    def path(self, value: object, where: str, bases: Callable[[str], bool]) -> None:
        if not isinstance(value, str):
            self.problem(where, "not a string")
            return
        base = basename(value)
        if value != base and value not in (WINDOWS_DIR + base, POSIX_DIR + base):
            self.problem(where, "a path directory that is not the placeholder")
        if not bases(base):
            self.problem(where, "a basename that is neither Ollama's nor a placeholder")

    def uuid(self, value: str, where: str) -> None:
        if not _PLACEHOLDER_UUID.fullmatch(value):
            self.problem(where, "a UUID that is not a placeholder")


def _check_ran(c: _Check, doc: object, where: str, call: str) -> None:
    d = c.keys(doc, where, RAN_KEYS)
    stdout = d.get("stdout", "")
    if not isinstance(stdout, str):
        c.problem(f"{where}.stdout", "not a string")
        return
    code = d.get("exit_code")
    if code is not None and type(code) is not int:  # `false` is no exit code
        c.problem(f"{where}.exit_code", "not an integer or null")
    for flag in ("overflow", "refused"):
        if flag in d and type(d[flag]) is not bool:  # any value but `false` is a failed run
            c.problem(f"{where}.{flag}", "not a boolean")
    if (
        type(code) is not int
        or code != 0
        or d.get("overflow") is not False
        or d.get("refused") is not False
    ):
        if stdout:
            c.problem(f"{where}.stdout", "a failed run's output is not dropped")
        return
    try:
        if call.startswith("inventory"):
            _check_inventory(c, parse_inventory(stdout), where)
        else:
            parse_apps(stdout)
            _check_apps(c, stdout, where)
    except Malformed:
        c.problem(f"{where}.stdout", "output the parsers refuse")


def _check_inventory(c: _Check, rows: list[InventoryRow], where: str) -> None:
    for n, row in enumerate(rows):
        at = f"{where}.stdout[{n}]"
        c.uuid(row.uuid, f"{at}.uuid")
        if not _GPU_NAME.fullmatch(row.name):
            c.problem(f"{at}.name", "a device name that is not a placeholder")
        bus = _BUS.fullmatch(row.bus_id)
        if bus is None:
            c.problem(f"{at}.pci.bus_id", "a bus id that is not a placeholder")
        else:
            c.buses.setdefault(int(bus.group(1), 16), f"{at}.pci.bus_id")


def _proc_base(base: str) -> bool:
    return is_ollama(base) or bool(_PROC_NAME.fullmatch(base))


def _check_apps(c: _Check, stdout: str, where: str) -> None:
    for n, line in enumerate(lines(stdout)):  # as `parse_apps` splits them
        at = f"{where}.stdout[{n}]"
        (row,) = parse_apps(line)
        c.uuid(row.gpu_uuid, f"{at}.gpu_uuid")
        c.pids.setdefault(row.pid, f"{at}.pid")
        c.path(row.process_name, f"{at}.process_name", _proc_base)
        used = line.rsplit(",", 1)[1].strip(BLANKS)
        if row.used_mib is None and used != UNKNOWN_USED and not _WORDS.fullmatch(used):
            c.problem(f"{at}.used_memory", "a bracketed value that is not plain words")


def _check_attempt(c: _Check, doc: object, where: str) -> None:
    d = c.keys(doc, where, frozenset(ATTEMPT_CALLS))
    for call in ("inventory_a", "apps", "inventory_b"):
        if call in d:
            _check_ran(c, d[call], f"{where}.{call}", call)
    if "service_tree" in d:
        t = c.keys(
            d["service_tree"], f"{where}.service_tree", frozenset({"pids", "error", "warnings"})
        )
        listed = t.get("pids", [])
        if not isinstance(listed, list) or not all(type(p) is int for p in listed):
            c.problem(f"{where}.service_tree.pids", "not a list of integers")
        for p in listed if isinstance(listed, list) else []:
            if type(p) is int:
                c.pids.setdefault(p, f"{where}.service_tree.pids")
        error = t.get("error")
        if error is not None and (not isinstance(error, str) or error not in TREE_ERRORS):
            c.problem(f"{where}.service_tree.error", "not a fixed error")
        warnings = t.get("warnings", [])
        if not isinstance(warnings, list) or any(w != CGROUP_V1 for w in warnings):
            c.problem(f"{where}.service_tree.warnings", "not the fixed warnings")
    if "api_ps" in d:
        ps = c.keys(d["api_ps"], f"{where}.api_ps", frozenset({"models", "error"}))
        error = ps.get("error")
        if error is not None and not (
            isinstance(error, str) and (error in PS_ERRORS or _ANSWERED.fullmatch(error))
        ):
            c.problem(f"{where}.api_ps.error", "not a fixed error")
        models = ps.get("models")
        if models is not None and not isinstance(models, list):
            c.problem(f"{where}.api_ps.models", "not a list or null")
        for n, m in enumerate(models if isinstance(models, list) else []):
            at = f"{where}.api_ps.models[{n}]"
            fields = c.keys(m, at, frozenset({"name", "size", "size_vram"}), all_=False)
            if "name" in fields and not _MODEL_NAME.fullmatch(str(fields["name"])):
                c.problem(f"{at}.name", "a model name that is not a placeholder")
            for k in ("size", "size_vram"):
                v = fields.get(k)
                if k in fields and v is not None and not number(v):
                    c.problem(f"{at}.{k}", "not a number or null")


def _check_once(c: _Check, doc: object) -> None:
    once = c.keys(doc, "once", ONCE_KINDS, all_=False)
    # Each a mapping whose keys are the script's own names; another key, or another type, is
    # a problem.
    which = c.keys(once.get("which", {}), "once.which", COMMANDS, all_=False)
    for name, value in which.items():
        if value is not None:
            c.path(value, f"once.which.{name}", {name, name + ".exe"}.__contains__)
    sysctl = c.keys(once.get("sysctl", {}), "once.sysctl", frozenset(APPLE_OIDS), all_=False)
    for oid, value in sysctl.items():
        if type(value) is not int and not (
            isinstance(value, dict)
            and len(value) == 1
            and (value.get("missing") is True or value.get("failed") is True)
        ):  # `true` itself, as `parse_recording` reads it: 1 and 1.0 compare equal to it
            c.problem(f"once.sysctl.{oid}", "not an integer, missing or failed")
    metal = once.get("metal")
    if metal is not None:
        m = c.keys(
            metal, "once.metal", frozenset({"has_unified_memory", "recommended_max_working_set"})
        )
        if "has_unified_memory" in m and type(m["has_unified_memory"]) is not bool:
            c.problem("once.metal.has_unified_memory", "not a boolean")
        if "recommended_max_working_set" in m and type(m["recommended_max_working_set"]) is not int:
            c.problem("once.metal.recommended_max_working_set", "not an integer")
    if "find_ollama_service" in once:
        f = c.keys(
            once["find_ollama_service"],
            "once.find_ollama_service",
            frozenset({"service", "reason"}),
        )
        if f.get("service") not in (None, SERVICE):
            c.problem("once.find_ollama_service.service", f"not {SERVICE!r} or null")
        if f.get("reason") not in FOUND_REASONS:
            c.problem("once.find_ollama_service.reason", "not a known reason")


def check_sanitised(recording: Mapping[str, object]) -> list[str]:
    """One problem per field not in a sanitised form, naming the field; [] when sanitised
    (§2.7, "Checking the sanitising"). A key outside Appendix A's shape is a problem, so a
    field the sanitiser never learned of can't pass. PIDs are the placeholders 101, 102, ...
    and bus ids 00000000:00:00.0, 00000000:01:00.0, ..., each with no gap, so a real one
    put back is out of their range."""
    c = _Check()
    top = c.keys(recording, "recording", frozenset({"platform", "settings", "once", "attempts"}))
    platform = top.get("platform")
    if not isinstance(platform, str) or platform not in PLATFORMS:
        c.problem("platform", f"not one of {sorted(PLATFORMS)}")
    s = c.keys(
        top.get("settings", {}),
        "settings",
        frozenset({"cuda_visible_devices", "cuda_device_order", "ollama_service"}),
    )
    visible = s.get("cuda_visible_devices")
    if visible is not None and not isinstance(visible, str):
        c.problem("settings.cuda_visible_devices", "not a string or null")
    elif visible:
        for e in visible.split(","):
            if not (_PLACEHOLDER_UUID.fullmatch(e) or INDEX_ENTRY.fullmatch(e) or e == "-1"):
                c.problem("settings.cuda_visible_devices", "an entry that is not a placeholder")
    if s.get("cuda_device_order") not in (None, *sorted(DEVICE_ORDERS)):
        c.problem("settings.cuda_device_order", "not a device order")
    if s.get("ollama_service") != SERVICE:
        c.problem("settings.ollama_service", f"not {SERVICE!r}")
    _check_once(c, top.get("once", {}))
    attempts = top.get("attempts", [])
    if not isinstance(attempts, list):
        c.problem("attempts", "not a list")
        attempts = []
    for i, a in enumerate(attempts):
        _check_attempt(c, a, f"attempts[{i}]")
    c.ranks(c.pids, FIRST_PID, "a PID")
    c.ranks(c.buses, 0, "a bus id")
    return c.problems


# --- The script and the tool ----------------------------------------------------------------------


def record(host: Host, attempts: int, service: str | None) -> tuple[RecordingHost, str]:
    """The fixed raw-call script (§2.7), by platform alone. Returns the recording host, which
    holds the calls unsanitised, and the service whose tree it read."""
    rec = RecordingHost(host)
    tool = rec.which("nvidia-smi")
    default = default_service(host.platform)
    read = service or default
    if host.platform == "darwin":
        rec.metal()
        for oid in APPLE_OIDS:
            rec.sysctl(oid)
    elif tool is not None:
        if service is None:
            read = rec.find_ollama_service(default).service or default
        for _ in range(attempts):
            rec.run([tool, *INVENTORY[1:]], COMMAND_TIMEOUT_S)
            rec.run([tool, *APPS[1:]], COMMAND_TIMEOUT_S)
            rec.service_tree(read, COMMAND_TIMEOUT_S)
            rec.api_ps(COMMAND_TIMEOUT_S)
            rec.run([tool, *INVENTORY[1:]], COMMAND_TIMEOUT_S)
    return rec, read


def _how_failed(r: Ran) -> str:
    if r.refused:
        return "refused: an abandoned command is still running"
    if r.overflow:  # before the timeout: an overflowed child not reaped has no exit code
        return "its output passed the cap"
    if r.exit_code is None:
        return "timed out"
    return f"exit {r.exit_code}"


def _sysctl_read(value: Sysctl | None) -> str:
    if isinstance(value, SysctlMissing):
        return "missing"
    if isinstance(value, SysctlFailed) or value is None:
        return "not readable"
    return str(value)


def summary(raw: Recording) -> list[str]:
    """What the tool found, from the raw calls alone, with no probe logic (§2.7). `raw` is the
    unsanitised recording. The summary is printed on the node and never leaves it, so it
    may name the service a lookup found, which the file never does; a lookup line only when
    a lookup was made, and none names a service when several match."""
    lines = [f"platform: {raw.platform}"]
    if raw.platform == "darwin":
        if raw.metal is None:
            lines.append("Metal: not readable")
        else:
            unified = "yes" if raw.metal.has_unified_memory else "no"
            lines.append(f"Metal: readable, unified memory: {unified}")
        lines.append(f"hw.optional.arm64: {_sysctl_read(raw.sysctl.get('hw.optional.arm64'))}")
        wired = _sysctl_read(raw.sysctl.get("iogpu.wired_limit_mb"))
        lines.append(f"iogpu.wired_limit_mb: {wired}")
        return lines
    if raw.which.get("nvidia-smi") is None:
        lines.append("devices: no supported GPU tool found (no nvidia-smi on PATH)")
        return lines
    first = raw.attempts[0].inventory_a
    if failed(first):
        lines.append(f"devices: nvidia-smi found but its inventory failed ({_how_failed(first)})")
    else:
        lines.append(f"devices: {len(parse_inventory(first.stdout))} (nvidia-smi's inventory)")
    if raw.found is None:  # no lookup was made (--service): no lookup line
        return lines
    if raw.found.service is not None:
        lines.append(f"service lookup: {raw.found.reason}: {raw.found.service}")
    else:  # no match, or several: none is named
        lines.append(
            f"service lookup: {raw.found.reason}: the default's tree was read;"
            " name the service with --service"
        )
    return lines


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="seriatim-capture",
        description="Record this node's capacity probe calls, sanitised (TD-slice-4b §2.7).",
    )
    p.add_argument("--out", required=True, type=Path, help="the recording to write")
    p.add_argument("--attempts", type=int, default=ATTEMPTS_DEFAULT, help="NVIDIA samples (1-32)")
    p.add_argument("--service", help="the Ollama service's name; skips the lookup")
    return p


def ollama_url(environ: Mapping[str, str]) -> str:
    """Ollama's URL as the sidecar resolves it: `SERIATIM_NODE_OLLAMA_URL`, else the
    `SERIATIM_NODE_CONFIG` file's `ollama_url`, else the default; checked by the sidecar's
    rules. Raises `ConfigError` naming the setting, never echoing the value: the config
    file's path is `SERIATIM_NODE_CONFIG`'s value, so its errors are one fixed message."""
    values: dict[str, Any] = {}
    if CONFIG_VAR in environ:
        try:
            values = _read_file(environ[CONFIG_VAR])
        except ConfigError:
            raise ConfigError(
                f"{CONFIG_VAR}: the file can't be read, is not valid TOML or has an unknown key"
            ) from None
    url = environ.get(URL_VAR, values.get("ollama_url", DEFAULT_OLLAMA_URL))
    try:
        TypeAdapter(AnyHttpUrl).validate_python(url)
    except ValidationError as e:
        raise ConfigError(f"{URL_VAR}: {e.errors()[0]['msg']}") from None
    _check_ollama_url(str(url))
    return str(url)


def _write(out: Path, text: str) -> None:
    """`text` to `out` through a temporary file created exclusively in its directory, so a
    name planted there is never followed, and renamed over it. Any failure removes the
    temporary file."""
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, out)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def main(
    argv: Sequence[str] | None = None,
    *,
    host: Host | None = None,
    environ: Mapping[str, str] = os.environ,
    out: TextIO = sys.stdout,
) -> int:
    """The tool. Returns 0 once the file is written; 1 when `which` found a basename the
    recording can't hold, the recording can't be sanitised, the check finds a problem or the
    file can't be written, and nothing is written; 2 for a bad argument or setting."""
    parser = _parser()
    args = parser.parse_args(argv)
    if not 1 <= args.attempts <= ATTEMPTS_MAX:
        parser.error(f"--attempts must be 1 to {ATTEMPTS_MAX}")
    visible = environ.get(VISIBLE_VAR)
    order = environ.get(ORDER_VAR)
    try:
        if order is not None and order not in DEVICE_ORDERS:
            raise ValueError(f"{ORDER_VAR}: must be one of {sorted(DEVICE_ORDERS)}")
        try:
            parse_visible(visible, order)
        except ValueError as e:
            raise ValueError(f"{VISIBLE_VAR}: {e}") from None
        if args.service is not None:
            try:
                check_service(args.service)
            except ValueError as e:
                raise ValueError(f"--service: {e}") from None
        url = ollama_url(environ)
    except (ValueError, ConfigError) as e:
        print(f"seriatim-capture: {e}", file=sys.stderr)
        return 2
    if host is None:
        from seriatim_node.host import RealHost

        host = RealHost(url, environ=environ)
    rec_host, read = record(host, args.attempts, args.service)
    raw = rec_host.recording(visible, order, read)
    for name, found in raw.which.items():  # e.g. an `nvidia-smi.cmd` that PATHEXT found
        base = basename(found or name)
        if base.lower() not in (name, name + ".exe"):
            print(
                f"seriatim-capture: {name} was found as {base}, which the recording can't hold"
                f" ({name} or {name}.exe); nothing was written",
                file=sys.stderr,
            )
            return 1
    try:
        clean = sanitise(raw)
    except CaptureError as e:
        print(f"seriatim-capture: {e}; nothing was written", file=sys.stderr)
        return 1
    doc = recording_json(clean)
    problems = check_sanitised(doc)
    if problems:
        for p in problems:
            print(f"seriatim-capture: not sanitised: {p}", file=sys.stderr)
        print("seriatim-capture: nothing was written", file=sys.stderr)
        return 1
    text = json.dumps(doc, indent=1) + "\n"
    try:
        _write(args.out, text)
    except OSError as e:
        print(f"seriatim-capture: cannot write {args.out}: {e.strerror or e}", file=sys.stderr)
        return 1
    out.write(text)
    for line in summary(raw):
        out.write(line + "\n")
    out.write(f"written: {args.out.resolve()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
