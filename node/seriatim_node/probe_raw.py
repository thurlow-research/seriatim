"""The capacity probes' raw calls and the settings' grammar (TD-slice-4b §2.2, §2.6).

What the capture tool (S4b-1), the NVIDIA probe (S4b-2) and `config.py` (S4b-4) share:

- `INVENTORY` and `APPS`: the two `nvidia-smi` queries (Q12), and their row parsers,
  `parse_inventory` and `parse_apps`, which raise `Malformed` for output the probe can't use;
- `parse_visible`: `SERIATIM_NODE_CUDA_VISIBLE_DEVICES`'s grammar (Q10, Q11), with
  `DEVICE_ORDERS`, CUDA's two device orders;
- `OLLAMA_EXECUTABLES` and `is_ollama`: the names an Ollama process runs under (Q20);
- `check_service` and `default_service`: the Ollama service's name and its per-platform
  default (Q8).

Standard library only, and nothing of the package, so `config.py` imports it without
importing `app` or `capacity` (§2.1, "Imports").
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

INVENTORY = (
    "nvidia-smi",
    "--query-gpu=index,uuid,name,memory.total,memory.used,memory.free,pci.bus_id",
    "--format=csv,noheader,nounits",
)
APPS = (
    "nvidia-smi",
    "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
    "--format=csv,noheader,nounits",
)

# The basenames an Ollama process runs under, compared case-insensitively (§2.2, Q20).
OLLAMA_EXECUTABLES = frozenset(
    {"ollama", "ollama.exe", "ollama_llama_server", "ollama_llama_server.exe"}
)
DEVICE_ORDERS = frozenset({"PCI_BUS_ID", "FASTEST_FIRST"})  # CUDA_DEVICE_ORDER's values
SERVICE_MAX = 256  # the longest service name `check_service` accepts (§2.6)

# ASCII digits only (str.isdigit takes other scripts' too), and at most 30 of them: no MiB
# figure is longer, and int() refuses more than 4300 digits with a ValueError of its own.
_DECIMAL = re.compile(r"[0-9]{1,30}")
_BRACKETED = re.compile(r"\[.*\]")  # `[N/A]`, `[Insufficient Permissions]`, ...: unknown
_HEX_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
UUID_ENTRY = re.compile("GPU-" + _HEX_UUID)  # used with fullmatch; the prefix case-sensitive
MIG_ENTRY = re.compile("MIG-" + _HEX_UUID)
INDEX_ENTRY = re.compile(r"0|[1-9][0-9]{0,29}")  # no sign, no leading zero, as _DECIMAL's bound


class Malformed(ValueError):
    """`nvidia-smi` output the probe can't use (§2.2). The message names the problem, never
    the output."""


@dataclass(frozen=True)
class InventoryRow:
    """One row of `INVENTORY`, in MiB as `nvidia-smi` gives it."""

    index: int
    uuid: str
    name: str
    total_mib: int
    used_mib: int
    free_mib: int
    bus_id: str


@dataclass(frozen=True)
class AppRow:
    """One row of `APPS`. `used_mib` is None when unknown (a bracketed value, Q12)."""

    gpu_uuid: str
    pid: int
    process_name: str
    used_mib: int | None


BLANKS = " \t"  # what a field is stripped of: nvidia-smi's padding, nothing else


def lines(stdout: str) -> list[str]:
    """The output's non-blank lines, split on `\\n` alone, each less one trailing `\\r`.
    Not `str.splitlines`, which also splits on `\\x0b`, `\\x0c`, `\\x1c`-`\\x1e`, `\\x85`,
    U+2028 and U+2029: one of those in a process's path would split its row in two, making
    the query malformed or forging a row. Here any such character stays in its field."""
    out = []
    for line in stdout.split("\n"):
        line = line.removesuffix("\r")
        if line.strip(BLANKS):
            out.append(line)
    return out


def _rows(stdout: str, least: int) -> list[list[str]]:
    """One row per non-blank line (`lines`), its fields split on `,` and stripped of
    `BLANKS`; a row with fewer than `least` fields is malformed."""
    rows = []
    for line in lines(stdout):
        fields = [f.strip(BLANKS) for f in line.split(",")]
        if len(fields) < least:
            raise Malformed(f"a row has {len(fields)} fields, not at least {least}")
        rows.append(fields)
    return rows


def _decimal(field: str, what: str) -> int:
    if not _DECIMAL.fullmatch(field):
        raise Malformed(f"{what} is not a decimal integer")
    return int(field)


def parse_inventory(stdout: str) -> list[InventoryRow]:
    """`INVENTORY`'s rows: `index` and `uuid` first, the three memory figures and
    `pci.bus_id` last, and `name` what lies between, joined back with `,`. Raises
    `Malformed` for a row with fewer than 7 fields, an index or memory figure that is not a
    decimal integer, `memory.used` or `memory.free` above `memory.total`, or a repeated
    UUID (compared case-insensitively) or index."""
    rows = []
    uuids: set[str] = set()
    indices: set[int] = set()
    for f in _rows(stdout, 7):
        total = _decimal(f[-4], "memory.total")
        used = _decimal(f[-3], "memory.used")
        free = _decimal(f[-2], "memory.free")
        if used > total or free > total:
            raise Malformed("memory.used or memory.free is above memory.total")
        row = InventoryRow(
            index=_decimal(f[0], "index"),
            uuid=f[1],
            name=",".join(f[2:-4]),
            total_mib=total,
            used_mib=used,
            free_mib=free,
            bus_id=f[-1],
        )
        if row.uuid.lower() in uuids or row.index in indices:
            raise Malformed("a UUID or an index is repeated")
        uuids.add(row.uuid.lower())
        indices.add(row.index)
        rows.append(row)
    return rows


def parse_apps(stdout: str) -> list[AppRow]:
    """`APPS`'s rows: `gpu_uuid` and `pid` first, `used_memory` last, `process_name` what lies
    between, joined back with `,` (a Windows path may hold one). Raises `Malformed` for a row
    with fewer than 4 fields, a `pid` that is not a decimal integer, or a `used_memory` that
    is neither a decimal integer nor bracketed. A bracketed one is unknown (None, Q12)."""
    rows = []
    for f in _rows(stdout, 4):
        used: int | None = None
        if not _BRACKETED.fullmatch(f[-1]):
            used = _decimal(f[-1], "used_memory")
        rows.append(AppRow(f[0], _decimal(f[1], "pid"), ",".join(f[2:-1]), used))
    return rows


@dataclass(frozen=True)
class Visible:
    """`SERIATIM_NODE_CUDA_VISIBLE_DEVICES`, parsed (§2.2, "Which devices"): every device
    (`all`), none (`none`, empty or `-1`), the `GPU-` and `MIG-` entries as written
    (`uuids`), or indices in the bus-id order (`indices`)."""

    kind: Literal["all", "none", "uuids", "indices"]
    uuids: tuple[str, ...] = ()
    indices: tuple[int, ...] = ()


def parse_visible(value: str | None, order: str | None) -> Visible:
    """The grammar of §2.6. Raises `ValueError`, naming the problem but not the setting (the
    caller names it), for an entry that is not a full `GPU-` or `MIG-` UUID or an index
    without sign or leading zero, an empty entry, a mixture of indices and UUIDs, a repeat
    (UUIDs case-insensitively, indices by value), and indices unless `order` is
    `PCI_BUS_ID` (Q11)."""
    if value is None:
        return Visible("all")
    if value in ("", "-1"):
        return Visible("none")
    uuids: list[str] = []
    indices: list[int] = []
    for entry in value.split(","):
        if UUID_ENTRY.fullmatch(entry) or MIG_ENTRY.fullmatch(entry):
            if entry.lower() in (u.lower() for u in uuids):
                raise ValueError("an entry is repeated")
            uuids.append(entry)
        elif INDEX_ENTRY.fullmatch(entry):
            if int(entry) in indices:
                raise ValueError("an entry is repeated")
            indices.append(int(entry))
        else:
            raise ValueError("each entry must be a full GPU- or MIG- UUID, or an index")
    if uuids and indices:
        raise ValueError("indices and UUIDs can't be mixed")
    if uuids:
        return Visible("uuids", uuids=tuple(uuids))
    if order != "PCI_BUS_ID":
        raise ValueError("indices need SERIATIM_NODE_CUDA_DEVICE_ORDER=PCI_BUS_ID")
    return Visible("indices", indices=tuple(indices))


def basename(path: str) -> str:
    """What follows the last `/` or `\\`: a process name's executable, on any OS."""
    return re.split(r"[/\\]", path)[-1]


def is_ollama(process_name: str) -> bool:
    """Whether a process name's basename, case-insensitively, is one of
    `OLLAMA_EXECUTABLES` (§2.2, Q20)."""
    return basename(process_name).lower() in OLLAMA_EXECUTABLES


def check_service(name: str) -> None:
    """The Ollama service's name (§2.6): 1 to `SERVICE_MAX` characters, no control
    characters, and not beginning with `-`, since it is passed to `systemctl` (§2.4). Raises
    `ValueError`, naming the problem but not the setting."""
    if not 1 <= len(name) <= SERVICE_MAX:
        raise ValueError(f"must be 1 to {SERVICE_MAX} characters")
    if any(unicodedata.category(c) == "Cc" for c in name):
        raise ValueError("must hold no control characters")
    if name.startswith("-"):
        raise ValueError("must not begin with '-'")


def default_service(platform: str) -> str:
    """The service the install script creates (REQ-16; §2.6, Q8): `seriatim-ollama` on
    Windows, S6's launchd label on macOS, where no probe reads it, and `ollama.service`
    elsewhere."""
    if platform == "win32":
        return "seriatim-ollama"
    if platform == "darwin":
        return "org.seriatim.ollama"
    return "ollama.service"
