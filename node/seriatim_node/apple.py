"""The Apple Silicon probe (TD-slice-4b §2.3; SPEC REQ-16): pure logic over the `Host` interface.

In order, the first rule that applies:
1. **Apple Silicon:** `sysctl hw.optional.arm64` is 1, and Metal, when it can be read, has
   unified memory. Metal's flag alone is not enough: an Intel Mac's integrated GPU has it
   too. A missing OID, any other value or Metal without unified memory is `none`; a failed
   read of the OID is `unavailable`;
2. **the total**, `sysctl hw.memsize`; unreadable, `unavailable`;
3. **the wired limit**, `sysctl iogpu.wired_limit_mb`: 0 when unset, null when unreadable;
4. **the budget**: a raised wired limit, else Metal's recommended working set, each capped
   at the total (`wired_limit`, `recommended_working_set`), else `unavailable`, never a
   fraction of RAM;
5. **pressure**, `sysctl kern.memorystatus_vm_pressure_level` through `PRESSURE`; any other
   value or a failed read is null with a `pressure_error`, and the rest of the report stands.

Memory other programs use is not subtracted (REQ-16, "The limitation"), so `devices` is
always empty. The reads have no timeout of their own (Q6's risk), so the deadline is unused.
"""

from __future__ import annotations

from seriatim_node.capacity import MIB, Host, Measured, SysctlMissing, unavailable

PRESSURE = {1: "normal", 2: "warn", 4: "critical"}

# The OIDs read, as the capture tool records them (§2.7).
ARM64 = "hw.optional.arm64"
MEMSIZE = "hw.memsize"
WIRED_LIMIT = "iogpu.wired_limit_mb"
PRESSURE_LEVEL = "kern.memorystatus_vm_pressure_level"

# The report's fixed errors (§4).
ARM64_UNREADABLE = "hw.optional.arm64 unreadable"
MEMSIZE_UNREADABLE = "hw.memsize unreadable"
NO_BUDGET = "no GPU budget: wired limit unset and Metal unreadable"
PRESSURE_UNREADABLE = "pressure level unreadable"
PRESSURE_UNMAPPED = "pressure level {} not mapped"


def probe(host: Host, deadline: float) -> Measured:
    """The Apple report (§2.3). `deadline` is unused: no read here can be bounded."""
    metal = host.metal()
    if metal is not None and metal.recommended_max_working_set < 0:
        metal = None  # no budget can be negative: as if Metal couldn't be read
    if metal is not None and not metal.has_unified_memory:
        return Measured("none")  # no Apple Silicon GPU lacks it: nothing more to read
    arm64 = host.sysctl(ARM64)  # read whatever Metal says: an Intel Mac's GPU is unified too
    if isinstance(arm64, SysctlMissing):  # an unknown OID: not Apple Silicon
        return Measured("none")
    if not isinstance(arm64, int):
        return unavailable(ARM64_UNREADABLE)
    if arm64 != 1:
        return Measured("none")
    total = host.sysctl(MEMSIZE)
    if not isinstance(total, int) or total <= 0:
        return unavailable(MEMSIZE_UNREADABLE)
    wired = host.sysctl(WIRED_LIMIT)
    wired_mb = wired if isinstance(wired, int) and wired >= 0 else None
    if wired_mb:
        usable, basis = min(wired_mb * MIB, total), "wired_limit"
    elif metal is not None:
        usable, basis = min(metal.recommended_max_working_set, total), "recommended_working_set"
    else:
        return unavailable(NO_BUDGET)
    level = host.sysctl(PRESSURE_LEVEL)
    pressure: str | None = None
    if isinstance(level, int):
        pressure = PRESSURE.get(level)
        error = None if pressure is not None else PRESSURE_UNMAPPED.format(level)
    else:
        error = PRESSURE_UNREADABLE
    return Measured(
        "apple-metal",
        usable_bytes=usable,
        basis=basis,
        total_bytes=total,
        wired_limit_mb=wired_mb,
        memory_pressure=pressure,
        pressure_error=error,
    )
