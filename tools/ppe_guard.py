"""The PPE launcher and guard behind `ppe/ppe` (SPEC §8.3; TD-slice-1 App. B, S0b).

Standard library only. It lives under tools/ so ruff, Bandit and the nosec lint cover it.

    ppe/ppe up [--ci]     check the effective configuration, start the PPE, pull the models
    ppe/ppe down [--ci]   stop it and remove its containers
    ppe/ppe purge [--ci]  down, then delete its volumes and ppe/data/ (the model cache)

**Where it may run.** Every command checks this first. `--ci` is accepted only when
`GITHUB_ACTIONS=true`. Without it, this is a local pre-check run, allowed only on the designated
CPU-only development host: the hostname must equal the contents of the gitignored
`ppe/.allowed-host`. The PPE never runs on, or connects to, a production or GPU machine.

**The guard** is an allowlist. Before anything starts, `up` renders the effective
configuration with `docker compose config`, resolves every bind source to its real path, and
refuses to start if any of these holds:
- a service uses a key that is not on SERVICE_KEYS (so `pid`, `ipc`, `userns_mode`,
  `devices`, `security_opt`, `cgroup_parent`, `sysctls`, `volumes_from`, `privileged` and the
  rest are refused), or a `deploy` key not on the deploy allowlists;
- `network_mode` is set to anything but `service:<another service of this project>`;
- a network or a named volume is external, or its effective name is not this project's own
  (`seriatim-ppe_<key>`: an explicit `name:` would reuse, and `down` would remove, another
  project's resource), or one by that name exists already with another Compose project's
  label, or none (Compose reuses and removes by name; `down` and `purge` check both, before
  they run);
  a network driver is not the default `bridge`, or a network has `driver_opts`; a volume
  driver is not `local`, or its `driver_opts` are anything but a bind of a device inside
  ppe/data/ (which `purge` deletes, so a volume's data goes with it: #250 F21), in a
  directory of its own: not ppe/data/ itself, and overlapping neither ollama, capture, config
  or keys.json there nor any service's bind source (#250 F27), nor another volume's device
  (#250 F31); `state-a` has any `driver_opts` (#250 F33); a mount type is not bind, volume or
  tmpfs;
- node-a does not mount `state-a`, writable and whole, at /var/lib/seriatim, or mounts
  anything else there or below it (#250 F32);
- the per-service limits, each times the service's `scale` or `deploy.replicas`, sum to more
  than 4 CPUs or 6 GiB (a service with no CPU or memory limit is unbounded, so it is refused
  too);
- a published port is not on 127.0.0.1;
- added capabilities beyond NET_RAW/NET_ADMIN on a capture container (`cap-*`, which must also
  drop all others), or any added capability on another service;
- a Docker socket mount, or a bind mount (including a bind-backed named volume, a config or a
  secret file) whose real path is outside ppe/, or contains `$` (Compose interpolates the
  checked file again at `up`);
- ppe/data, ppe/data/ollama, ppe/data/capture or ppe/data/config is a symlink or resolves
  outside ppe/ (checked before anything is created; capture/ is opened up only after the
  guard passes);
- a Docker endpoint (`DOCKER_HOST`, or the current Docker context) that is not a local unix
  socket.
`up` writes the configuration it checked, with the resolved bind sources, to a file of mode
0600 in a fresh private temporary directory, checks the file's hash again just before
`compose up`, and starts the PPE from that file. Docker therefore gets the real paths the guard
checked, not paths a symlink could redirect after the check. The file differs from the checked
configuration only in `state-a`: an external volume of the same name, which `up` itself
creates from the checked driver (`starting_config`).

**The admin state** (SPEC REQ-19a; TD-slice-4c §9). node-a's persistent state directory is
the named volume `state-a`. `up` creates it, if it is missing, with the label
`org.seriatim.ppe.first-init` and the configured driver, and starts Compose with it
as external, so Compose never makes one without the label (#250 F17, F19). A `purge` after
Compose's check and before node-a's container is created leaves Docker to make the volume at
the mount, with no labels at all. A volume with no labels, or another project's, is never
taken as the project's, since its name alone says nothing of its origin (#250 F23, F24, F28):
`up`, `down` and `purge` refuse one that exists when they begin. If node-a mounts one after
`compose up` (made at the mount, or one `docker volume create` reused, which Docker does for
an existing name), `up` removes node-a's container and stops, and the volume is left as it
is: the next `up`, `down` and `purge` refuse it until it is removed by hand. The state
volume uses Docker's own storage, with no `driver_opts`, since node-a's state directory must be
root's and a bind device a launcher makes is not (#250 F33), and node-a mounts it, writable
and whole, at its state directory, with nothing else there (#250 F32). After `compose
up`, one exec in node-a's container, named before the label is read, so it mounts the volume
whose label is read (#250 F18), looks in the volume for
`.ppe-initialised`, a regular file (anything else there stops `up`). With none, and with the
volume's pending mark (below) or a state file there to recheck, it runs `seriatim-node
init-state`, as a node's install step does, then writes the file, and `up` restarts node-a
so its startup read finds an online state. With the file there, the volume is left as it
is: an ordinary start never re-initialises lost state. The first-init label's value is a
nonce. Just before it makes the state volume, `up` makes an empty pending mark named for it
(`seriatim-ppe_state-a-first-init-<nonce>`, labelled with the nonce), and removes it once the
record is written. Only a volume whose pending mark exists gets a first initialisation, so
one whose files are lost later, record and all, is not taken for a new one: its lost state
stays offline (#250 F30). Removing a mark only ever withholds an initialisation: a mark that
`docker volume prune --all` removes before the first initialisation finishes leaves the
volume offline until a `purge`, never re-initialised. The one gap left: an `up` cut short
between the record and the mark's removal, whose volume then loses all its files before the
next `up`, is initialised again by that `up`. `purge` deletes the volume and, once it
is gone, the project's pending marks, but never a volume the configuration declares (#250
F34).

**The lock** (#250 F35, F37). `up`, `down` and `purge` each hold the daemon's PPE lock from
their endpoint check to their end (`lifecycle_lock`), so none overlaps another from any
checkout or socket, and pin that endpoint for every Docker call. What the lock does not cover
(a Docker prune, a volume removed by hand) the rules here still handle, and the tests check.

The record lives in the volume, so it is created and removed with it (#250 F12, F13); the
check, init-state and the write are one exec (F15). SPEC §8.3 says what an `up` cut short or
failed, or a volume made before the record existed (F14), leaves, and what the next `up` does.

**The keys** (TD-slice-4a §6; S4a-R16). node-a runs as a node runs, with keys and without
test mode. Each `up` makes a new `infer` key and a new `admin` key, in `seriatim-node keygen`'s
format:
- `ppe/data/keys.json` (mode 0600) holds the two keys, for the PPE tests to send;
- `ppe/data/config/node.toml` is ppe/node.toml with the two `[[keys]]` tables (their SHA-256
  digests, never the keys) appended; compose.yaml binds it read-only into node-a. It is mode
  0644: node-a runs as root with every capability dropped, so without CAP_DAC_OVERRIDE it
  can read only what any user can.
Both live under the gitignored ppe/data/, so no key is ever committed. If either path exists
as anything but a regular file or a symlink (a directory, which Docker makes at a missing bind
source), `up` refuses before it writes anything. Until the keys are written, a key-less copy
of ppe/node.toml stands in when node.toml is missing or a symlink, so the bind source exists
when the guard resolves it.

The keys are written last, after the guard and the hash check, just before `compose up`: an
`up` refused by either changes neither file's keys, so a running PPE keeps the keys keys.json holds.
node.toml is written before keys.json. Each is written to a new temporary file beside it and
renamed over the old one, so a symlink left there is replaced, never followed, and a failed
write removes its temporary file and leaves the file it was to replace as it was. If keys.json
fails after node.toml was replaced, a running node-a still has the old keys (it reads them
only when it starts) and keys.json still holds them, so the two match until node-a next
starts. `up` recreates the containers, so node-a reads the new keys. A `compose up` that fails
part-way can leave the new keys in both files while an old node-a still runs on the old ones;
the next successful `up` repairs that, with new keys and recreated containers. `--remove-orphans`
removes containers of this project that the file no longer has (an older PPE's fwd-a).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath

try:
    import fcntl
except ImportError:  # Windows, where check_endpoint refuses Docker's named pipe anyway
    fcntl = None  # type: ignore[assignment]

PPE_DIR = Path(__file__).resolve().parent.parent / "ppe"
COMPOSE_FILE = PPE_DIR / "compose.yaml"
DATA_DIR = PPE_DIR / "data"
DATA_OWN = ("ollama", "capture", "config", "keys.json")  # what `up` writes in ppe/data/
ALLOWED_HOST = PPE_DIR / ".allowed-host"
KEY_PREFIX = "seriatim_"  # seriatim-node keygen's format (TD-slice-2 §7, Q2)
KEY_IDS = {"infer": "ppe-infer", "admin": "ppe-admin"}  # scope: key id
PROJECT = "seriatim-ppe"
OLLAMA_URL = "http://127.0.0.1:11434"
OWNER_LABEL = "com.docker.compose.project"
STATE_VOLUME = "state-a"  # node-a's persistent state directory (compose.yaml; REQ-19a)
STATE_NAME = f"{PROJECT}_{STATE_VOLUME}"  # its Docker name; namespace_refusals allows no other
STATE_DIR = "/var/lib/seriatim"  # where compose.yaml mounts the state volume in node-a
# The record of a finished first initialisation: a regular file in the state volume, written
# once init-state has succeeded, so it goes with the volume (#250 F12, F13).
INITIALISED = f"{STATE_DIR}/.ppe-initialised"
# On a state volume `up` created itself: such a volume without the record has not finished
# its first initialisation. One without the label predates the record (#250 F14).
FIRST_INIT_LABEL = "org.seriatim.ppe.first-init"
NONCE = re.compile(r"[0-9a-f]{16}")  # FIRST_INIT_LABEL's value: one per volume `up` creates
# The evidence, outside the volume, that the first initialisation of the volume labelled with
# this nonce is still to finish: an empty volume of its own, made before the state volume and
# removed once the record is written, seen from any checkout on the daemon. Its absence
# withholds an initialisation, so a pruned mark keeps lost state offline (#250 F30). It
# carries PENDING_LABEL, with the nonce, so `purge` removes only marks (#250 F34).
PENDING_MARK = f"{STATE_NAME}-first-init-"
PENDING_LABEL = "org.seriatim.ppe.first-init-pending"
INIT_STATE_ARGS = ("-m", "seriatim_node", "init-state")


def first_init_script(state_dir: str, init_args: tuple[str, ...]) -> str:
    """The program `up` runs in node-a, in one exec, so the record lands in the volume
    init-state initialised and no other (#250 F15). Its argument is `new` for a volume `up`
    created and whose pending mark exists. It prints `kept` (the record is there) or
    `initialised` last; it exits nonzero, with the reason, on a record that is not a regular
    file (#250 F16), on a volume with no state and no pending mark (an older volume, #250 F14,
    or one whose first initialisation finished, #250 F30), or when init-state fails."""
    return f"""\
import os, stat, subprocess, sys
d = {state_dir!r}
record = os.path.join(d, ".ppe-initialised")
def kind(p):
    try:
        mode = os.lstat(p).st_mode
    except FileNotFoundError:
        return "absent"
    return "file" if stat.S_ISREG(mode) else "other"
k = kind(record)
if k == "other":
    sys.exit(record + " is not a regular file; purge the PPE to start it afresh")
if k == "file":
    print("kept")
    sys.exit(0)
if sys.argv[1] != "new" and kind(os.path.join(d, "node-state.json")) == "absent":
    sys.exit("the state volume has no state and no pending mark (its first initialisation "
             "finished, the volume predates the record, or the mark was pruned or purged "
             "before it finished): lost state stays "
             "offline (SPEC REQ-19a); purge the PPE to start it afresh")
sys.stdout.flush()
done = subprocess.run([sys.executable, *{init_args!r}])
if done.returncode:
    sys.exit("init-state exited %d" % done.returncode)
fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
os.fsync(fd)
os.close(fd)
fd = os.open(d, os.O_RDONLY)
os.fsync(fd)
os.close(fd)
print("initialised")
"""


# Run with `docker exec` in the node-a container `compose ps` named (#250 F18).
FIRST_INIT = ("python", "-c", first_init_script(STATE_DIR, INIT_STATE_ARGS))
MODELS = ("qwen2.5:0.5b", "qwen2.5:1.5b", "all-minilm:22m")  # no `ollama cp` aliases
MAX_CPUS = 4.0
MAX_MEMORY = 6 * 1024**3
CAPTURE_CAPS = frozenset({"NET_RAW", "NET_ADMIN"})
READY_TIMEOUT = 120
# The service keys known to be safe; any other is refused. Keys that can share the host (pid,
# ipc, userns_mode, devices, security_opt, cgroup_parent, sysctls, volumes_from, privileged,
# extra_hosts, build, ...) are absent on purpose. Where a key is allowed but some of its values
# are not (network_mode, ports, cap_add, volumes), refusals() checks the values.
SERVICE_KEYS = frozenset(
    {
        "cap_add",
        "cap_drop",
        "command",
        "cpus",
        "depends_on",
        "deploy",
        "entrypoint",
        "environment",
        "image",
        "mem_limit",
        "network_mode",
        "networks",
        "ports",
        "scale",
        "volumes",
    }
)
DEPLOY_KEYS = frozenset({"placement", "replicas", "resources"})
RESOURCE_KEYS = frozenset({"limits"})  # not reservations, which can claim devices (GPUs)
LIMIT_KEYS = frozenset({"cpus", "memory"})
MOUNT_TYPES = frozenset({"bind", "volume", "tmpfs"})  # not npipe, image or cluster


class GuardError(Exception):
    """The PPE must not start here; the message says why."""


def _cpus(value: object) -> float:
    return float(value)  # compose renders cpus as a number or a numeric string


def _memory(value: object) -> int:
    """Bytes, from compose's rendered form (an integer or a numeric string)."""
    return int(value)


def _limit(service: dict, deploy_key: str, service_key: str, parse) -> float | None:
    """The tightest limit a service declares, or None when it declares none."""
    limits = (((service.get("deploy") or {}).get("resources") or {}).get("limits")) or {}
    values = [parse(v) for v in (limits.get(deploy_key), service.get(service_key)) if v]
    return min(values) if values else None


def _instances(service: dict) -> int:
    """How many containers a service starts: its `scale` or `deploy.replicas`, else 1."""
    counts = [service.get("scale"), (service.get("deploy") or {}).get("replicas")]
    return max([int(c) for c in counts if c is not None] or [1])


def _unknown(name: str, where: str, keys: object, allowed: frozenset[str]) -> list[str]:
    return [
        f"{name}: {where} {k} is not on the allowlist" for k in sorted(set(keys or ()) - allowed)
    ]


def _inside(path: str, root: Path) -> bool:
    real = Path(os.path.realpath(path))
    return real == root or root in real.parents


def refusals(config: dict, ppe_dir: Path | None = None) -> list[str]:
    """Every §8.3 rule the effective configuration breaks; empty when it may start."""
    root = Path(os.path.realpath(ppe_dir or PPE_DIR))
    out: list[str] = []
    binds: list[str] = []  # each service's bind source, resolved
    devices: list[tuple[str, str]] = []  # each named volume's bind device, resolved
    services = config.get("services") or {}
    if not services:
        out.append("the configuration has no services")
    cpus = memory = 0.0
    for name, svc in sorted(services.items()):
        svc = svc or {}
        deploy = svc.get("deploy") or {}
        resources = deploy.get("resources") or {}
        out += _unknown(name, "service key", svc, SERVICE_KEYS)
        out += _unknown(name, "deploy key", deploy, DEPLOY_KEYS)
        out += _unknown(name, "deploy.resources key", resources, RESOURCE_KEYS)
        out += _unknown(name, "deploy.resources.limits key", resources.get("limits"), LIMIT_KEYS)
        n = _instances(svc)
        c = _limit(svc, "cpus", "cpus", _cpus)
        m = _limit(svc, "memory", "mem_limit", _memory)
        if c is None:
            out.append(f"{name}: no CPU limit, so the 4-CPU total is unbounded")
        else:
            cpus += c * n
        if m is None:
            out.append(f"{name}: no memory limit, so the 6 GiB total is unbounded")
        else:
            memory += m * n
        for port in svc.get("ports") or []:
            host_ip = port.get("host_ip") if isinstance(port, dict) else None
            if host_ip != "127.0.0.1":
                out.append(
                    f"{name}: port {port} is published on {host_ip or 'every address'}"
                    ", not 127.0.0.1"
                )
        mode = svc.get("network_mode")
        if mode is not None and mode not in {f"service:{s}" for s in services if s != name}:
            out.append(
                f"{name}: network_mode: {mode}; only service:<another service of this "
                "project> is allowed"
            )
        added = {str(c).upper().removeprefix("CAP_") for c in svc.get("cap_add") or []}
        dropped = {str(c).upper() for c in svc.get("cap_drop") or []}
        if name.startswith("cap-"):
            if added - CAPTURE_CAPS:
                out.append(
                    f"{name}: capabilities {sorted(added - CAPTURE_CAPS)} beyond NET_RAW/NET_ADMIN"
                )
            if "ALL" not in dropped:
                out.append(
                    f"{name}: a capture container must drop all other capabilities "
                    "(cap_drop: [ALL])"
                )
        elif added:
            out.append(
                f"{name}: added capabilities {sorted(added)}; only capture containers "
                "(cap-*) may add NET_RAW/NET_ADMIN"
            )
        for vol in svc.get("volumes") or []:
            vol = vol if isinstance(vol, dict) else {"type": "bind", "source": str(vol)}
            source, target = str(vol.get("source") or ""), str(vol.get("target") or "")
            kind = vol.get("type")
            if kind not in MOUNT_TYPES:
                out.append(f"{name}: mount type {kind} is not on the allowlist")
            if "docker.sock" in source or "docker.sock" in target:
                out.append(f"{name}: mounts the Docker socket ({source or target})")
            elif kind == "bind":
                out += _host_path(f"{name}: bind mount", source, root)
                if source:
                    binds.append(os.path.realpath(source))
    if cpus > MAX_CPUS:
        out.append(f"the CPU limits sum to {cpus:g}, above {MAX_CPUS:g}")
    if memory > MAX_MEMORY:
        out.append(f"the memory limits sum to {memory / 1024**3:.3g} GiB, above 6 GiB")
    out += namespace_refusals(config)
    for name, net in sorted((config.get("networks") or {}).items()):
        net = net or {}
        if net.get("external"):
            out.append(f"network {name}: external networks are refused")
        if net.get("driver") == "host":
            out.append(f"network {name}: the host driver is host networking")
        elif net.get("driver") not in (None, "bridge"):
            out.append(f"network {name}: driver {net['driver']}; only bridge is allowed")
        if net.get("driver_opts"):
            out.append(f"network {name}: driver_opts are refused")
    for name, vol in sorted((config.get("volumes") or {}).items()):
        vol = vol or {}
        if vol.get("external"):
            out.append(f"volume {name}: external volumes are refused")
        if vol.get("driver") not in (None, "local"):
            out.append(f"volume {name}: driver {vol['driver']}; only local is allowed")
        opts = vol.get("driver_opts") or {}
        if not opts:
            continue
        if name == STATE_VOLUME:
            # node-a's state directory must be root's, with no group or other bits. A
            # launcher run without root makes a bind device its own, which node-a, with every
            # capability dropped, can neither use nor change; Docker makes its own storage
            # root's (#250 F33).
            out.append(
                f"volume {name}: driver_opts {opts}; node-a's state volume must use Docker's "
                "own storage"
            )
            continue
        device = str(opts.get("device") or "")
        bind = "bind" in str(opts.get("o", "")).split(",")
        known = set(opts) <= {"type", "o", "device"} and opts.get("type") == "none"
        if not (known and bind and device):
            out.append(
                f"volume {name}: driver_opts {opts}; only a bind inside ppe/data/ is allowed"
            )
        else:
            # Inside ppe/data/, which `purge` deletes: Docker's removal of a bind-backed volume
            # leaves its device's files, so one elsewhere would outlive a purge (#250 F21).
            where = _host_path(f"volume {name}: bind device", device, root / "data", "ppe/data/")
            # Not ppe/data/ itself, one of `up`'s own paths in it, or a path that overlaps a
            # service's bind source (ppe/data/node, which CI stages, among them): the volume's
            # files would mix with theirs (#250 F27).
            data = Path(os.path.realpath(root / "data"))
            used = [str(data / own) for own in DATA_OWN] + binds
            if not where and (
                Path(os.path.realpath(device)) == data
                or any(_inside(device, Path(u)) or _inside(u, Path(device)) for u in used)
            ):
                where = [
                    f"volume {name}: bind device {device} is ppe/data/, or overlaps one of "
                    f"up's own paths there ({', '.join(DATA_OWN)}) or a service's bind "
                    "source; give it a directory of its own in ppe/data/"
                ]
            out += where
            if not where:
                devices.append((name, os.path.realpath(device)))
    # Each bind device a directory of its own: one inside another volume's would mix the two
    # volumes' files (#250 F31).
    for i, (a, da) in enumerate(devices):
        for b, db in devices[i + 1 :]:
            if _inside(da, Path(db)) or _inside(db, Path(da)):
                out.append(f"volumes {a} and {b}: their bind devices {da} and {db} overlap")
    out += state_mount_refusals(config)
    for kind in ("configs", "secrets"):
        for name, item in sorted((config.get(kind) or {}).items()):
            f = (item or {}).get("file")
            if f:
                out += _host_path(f"{kind[:-1]} {name}: file", str(f), root)
    return out


def namespace_refusals(config: dict) -> list[str]:
    """A network or named volume whose effective name is not `<project>_<key>`.

    Compose renders each one's `name`. An explicit `name:` outside the project's namespace
    would make `up` reuse another project's resource and `down` remove it. External ones are
    refused on their own, and Compose never removes them.
    """
    out = []
    for kind, label in (("networks", "network"), ("volumes", "volume")):
        for key, item in sorted((config.get(kind) or {}).items()):
            item = item or {}
            name = item.get("name")
            # Compose v2 renders `name` for every network and named volume; one it leaves out
            # can only have the default, `<project>_<key>`.
            if not item.get("external") and name is not None and name != f"{PROJECT}_{key}":
                out.append(
                    f"{label} {key}: its name {name} is outside the project's own ({PROJECT}_{key})"
                )
    return out


def state_mount_refusals(config: dict) -> list[str]:
    """node-a must mount the state volume, writable and whole, at its state directory, with
    no other mount there or below it: `up` reads the volume's labels and runs the first-init
    step in node-a, so the two must be the same storage (#250 F32)."""
    node_a = (config.get("services") or {}).get("node-a") or {}
    here = PurePosixPath(STATE_DIR)
    mounts = []
    for v in node_a.get("volumes") or []:
        if not isinstance(v, dict):  # short form, `source:target[:mode]` (or a bare target)
            parts = str(v).split(":")
            v = {"type": "bind", "target": parts[1] if len(parts) > 1 else parts[0]}
        raw = str(v.get("target") or "/")
        target = PurePosixPath(raw)
        # A target not in normal form (`..`, `//`, relative) could name the state directory
        # in a spelling the comparison misses, so it counts as one there.
        odd = raw != posixpath.normpath(raw) or raw.startswith("//") or not raw.startswith("/")
        if odd or target == here or here in target.parents:
            mounts.append(v)
    ok = (
        len(mounts) == 1
        and mounts[0].get("type") == "volume"
        and mounts[0].get("source") == STATE_VOLUME
        and mounts[0].get("target") == STATE_DIR
        and not mounts[0].get("read_only")
        and not (mounts[0].get("volume") or {}).get("subpath")
        and STATE_VOLUME in (config.get("volumes") or {})
    )
    if ok:
        return []
    return [
        f"node-a: it must mount the volume {STATE_VOLUME}, writable and whole, at {STATE_DIR}, "
        "and nothing else there or below it"
    ]


def _host_path(what: str, path: str, root: Path, where: str = "ppe/") -> list[str]:
    """Refuse a host path outside `root` (`where`), or one Compose would interpolate again at
    `up`."""
    if not _inside(path, root):
        return [f"{what} {path} is outside {where}"]
    if "$" in path:
        return [f"{what} {path} contains '$', which Compose would interpolate at up"]
    return []


def resolve_binds(config: dict) -> dict:
    """A copy of the configuration with every bind source replaced by its real path.

    The guard checks these resolved paths and Docker starts from them, so a symlink swapped
    in after the check can't redirect a mount.
    """
    config = copy.deepcopy(config)
    for svc in (config.get("services") or {}).values():
        for vol in (svc or {}).get("volumes") or []:
            if isinstance(vol, dict) and vol.get("type") == "bind" and vol.get("source"):
                vol["source"] = os.path.realpath(str(vol["source"]))
    for vol in (config.get("volumes") or {}).values():
        opts = (vol or {}).get("driver_opts") or {}
        if opts.get("device") and "bind" in str(opts.get("o", "")):
            opts["device"] = os.path.realpath(str(opts["device"]))
    for kind in ("configs", "secrets"):
        for item in (config.get(kind) or {}).values():
            if (item or {}).get("file"):
                item["file"] = os.path.realpath(str(item["file"]))
    return config


def check_data_dirs(ppe_dir: Path, dirs: tuple[Path, ...]) -> None:
    """Refuse before any mkdir or chmod if a data directory is a symlink or leaves ppe/."""
    root = Path(os.path.realpath(ppe_dir))
    for d in dirs:
        if d.is_symlink():
            raise GuardError(f"{d} is a symlink; the PPE's data directories must be real")
        if not _inside(str(d), root):
            raise GuardError(f"{d} resolves outside ppe/")


def write_checked(config: dict) -> tuple[Path, str]:
    """Write the checked configuration, mode 0600, in a fresh private temporary directory.

    Returns the file and the SHA-256 of what was written.
    """
    data = json.dumps(config, indent=1).encode("utf-8")
    path = Path(tempfile.mkdtemp(prefix="seriatim-ppe-")) / "effective-compose.json"
    try:
        with open(path, "xb", opener=lambda p, fl: os.open(p, fl, 0o600)) as f:
            f.write(data)
    except BaseException:
        shutil.rmtree(path.parent, ignore_errors=True)  # not left behind (#250 F7)
        raise
    return path, hashlib.sha256(data).hexdigest()


def check_unchanged(path: Path, digest: str) -> None:
    """Refuse to start if the checked file changed after the guard wrote it."""
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise GuardError(f"{path} changed after the guard checked it")


def check_where(ci: bool, env: dict[str, str], hostname: str, allowed_host: Path) -> None:
    """Refuse a --ci run outside GitHub Actions, or a local run on any other host."""
    if ci:
        if env.get("GITHUB_ACTIONS") != "true":
            raise GuardError("--ci is accepted only when GITHUB_ACTIONS=true")
        return
    try:
        allowed = allowed_host.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise GuardError(
            f"local runs need {allowed_host.name} naming this designated CPU-only host"
        ) from None
    if not allowed or allowed != hostname:
        raise GuardError(f"this host ({hostname}) is not the one {allowed_host.name} names")


def check_endpoint(env: dict[str, str], context_host: str) -> None:
    """Refuse any Docker endpoint that is not a local unix socket."""
    docker_host = env.get("DOCKER_HOST", "")
    if docker_host and not docker_host.startswith("unix://"):
        raise GuardError(f"DOCKER_HOST={docker_host} is not the local socket")
    if not docker_host and not context_host.startswith("unix://"):
        raise GuardError(f"the Docker context's endpoint {context_host} is not the local socket")


def _replace(path: Path, data: bytes, mode: int) -> None:
    """Write `path` as a new file of `mode`, renamed over whatever was there."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_keys(ppe_dir: Path, data_dir: Path) -> None:
    """New `infer` and `admin` keys: the keys in data/keys.json, their tables in
    data/config/node.toml after ppe/node.toml's own settings (the module's docstring)."""
    keys = {scope: KEY_PREFIX + secrets.token_urlsafe(32) for scope in KEY_IDS}
    tables = "".join(
        f'\n[[keys]]\nid = "{KEY_IDS[scope]}"\nscope = "{scope}"\n'
        f'sha256 = "{hashlib.sha256(key.encode("ascii")).hexdigest()}"\n'
        for scope, key in keys.items()
    )
    config = (ppe_dir / "node.toml").read_text(encoding="utf-8") + tables
    # node.toml first, keys.json second. A running node-a read its keys when it started, and
    # keys.json holds those keys until it is replaced. So if keys.json's write fails after
    # node.toml's, the running node-a and keys.json still agree (until node-a next starts),
    # and the tests' keys still work. In the other order that failure would leave keys.json
    # holding new keys that the running node-a has never read.
    _replace(data_dir / "config" / "node.toml", config.encode("utf-8"), 0o644)
    _replace(data_dir / "keys.json", json.dumps(keys, indent=1).encode("utf-8"), 0o600)


def check_key_files(paths: tuple[Path, ...]) -> None:
    """Refuse a key file's path that holds anything but a regular file or a symlink.

    Docker makes a directory at a bind source that is missing, and no file can be renamed
    over a directory, so `up` would fail part-way; it refuses before writing anything instead.
    """
    for path in paths:
        # A file where data/config should be a directory: checked first, because lstat below
        # it raises NotADirectoryError on POSIX but FileNotFoundError on Windows.
        if os.path.lexists(path.parent) and not path.parent.is_dir():
            raise GuardError(f"{path.parent} exists but is not a directory; remove it")
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise GuardError(
                f"{path} exists but is neither a regular file nor a symlink; remove it, and "
                "`ppe/ppe up` writes it again"
            )


def run(*cmd: str, capture: bool = False) -> str:
    r = subprocess.run(cmd, check=False, capture_output=capture, text=True)
    if r.returncode != 0:
        detail = f": {r.stderr.strip()}" if capture and r.stderr else ""
        raise GuardError(f"{' '.join(cmd[:4])} ... exited {r.returncode}{detail}")
    return r.stdout if capture else ""


def compose(*args: str, file: Path = COMPOSE_FILE, capture: bool = False) -> str:
    return run("docker", "compose", "-p", PROJECT, "-f", str(file), *args, capture=capture)


def existing(kind: str) -> dict[str, str]:
    """Docker's volumes or networks (`kind`): each name, with its Compose project label."""
    fmt = "{{.Name}}\t{{.Label " + f'"{OWNER_LABEL}"' + "}}"
    out = run("docker", kind, "ls", "--format", fmt, capture=True)
    return {name: owner for name, _, owner in (line.partition("\t") for line in out.splitlines())}


def _named(config: dict, kind: str) -> list[tuple[str, str]]:
    """Each non-external network or named volume (`kind`): its key and effective name."""
    items = sorted((config.get(kind) or {}).items())
    return [
        (k, (i or {}).get("name") or f"{PROJECT}_{k}")
        for k, i in items
        if not (i or {}).get("external")
    ]


def ownership_refusals(config: dict) -> list[str]:
    """A network or named volume that exists already with another owner (#250 F1).

    Compose reuses one by name at `up` and removes one by name at `down --volumes` without
    comparing its project label, so a matching name is not enough.
    """
    out = []
    for kind, label in (("networks", "network"), ("volumes", "volume")):
        found = existing(label)
        for key, name in _named(config, kind):
            if name in found and found[name] != PROJECT:
                owner = found[name] or "no Compose project"
                out.append(f"{label} {key}: {name} exists already and belongs to {owner}")
    return out


def create_state_volume(config: dict) -> None:
    """Create node-a's state volume if it does not exist yet, with Compose's labels (so
    Compose takes it as the project's own) and FIRST_INIT_LABEL, which marks it from its
    creation on, so an `up` cut short anywhere before the record leaves a volume the next
    `up` finishes (#250 F14). The name is the project's own: `namespace_refusals` refuses
    any other. It gets the checked configuration's driver; `refusals` allows it no
    `driver_opts` (#250 F19, F33), so it is in Docker's own storage. Docker reuses a volume
    made under the name meanwhile, so the volume's labels, read after `compose up`, decide
    what it is (`state_volume_is_new`), not this call (#250 F23). Its pending mark is made
    first, so a labelled volume has one until its record is written (#250 F30)."""
    name = STATE_NAME
    if name in existing("volume"):
        return
    vol = (config.get("volumes") or {}).get(STATE_VOLUME) or {}
    nonce = secrets.token_hex(8)
    mark = ("--label", f"{OWNER_LABEL}={PROJECT}", "--label", f"{PENDING_LABEL}={nonce}")
    run("docker", "volume", "create", *mark, PENDING_MARK + nonce, capture=True)
    labels = {OWNER_LABEL: PROJECT, "com.docker.compose.volume": STATE_VOLUME}
    labels[FIRST_INIT_LABEL] = nonce
    flags = [arg for k, v in labels.items() for arg in ("--label", f"{k}={v}")]
    if vol.get("driver"):
        flags += ["--driver", str(vol["driver"])]
    run("docker", "volume", "create", *flags, name, capture=True)


def pending_marks() -> set[str]:
    """The project's pending marks: each volume named PENDING_MARK and a nonce, with that
    nonce as its PENDING_LABEL and the project's Compose label. A volume merely named like
    one is not one (#250 F34)."""
    fmt = "\t".join("{{.Label " + f'"{k}"' + "}}" for k in (PENDING_LABEL, OWNER_LABEL))
    fmt, filt = "{{.Name}}\t" + fmt, f"label={PENDING_LABEL}"
    out = run("docker", "volume", "ls", "--format", fmt, "--filter", filt, capture=True)
    marks = set()
    for line in out.splitlines():
        name, nonce, owner = (line.split("\t") + ["", ""])[:3]
        if owner == PROJECT and NONCE.fullmatch(nonce) and name == PENDING_MARK + nonce:
            marks.add(name)
    return marks


def starting_config(config: dict) -> dict:
    """The checked configuration as `up` starts it: node-a's state volume is external, by
    its name, so `compose up` fails on a missing one rather than making a replacement
    without FIRST_INIT_LABEL, as a `purge` from another checkout after
    `create_state_volume` would leave it (#250 F17). The next `up` creates it again."""
    config = copy.deepcopy(config)
    config.setdefault("volumes", {})[STATE_VOLUME] = {"external": True, "name": STATE_NAME}
    return config


def node_a_container(effective: Path) -> str:
    """The id of node-a's container, read before the state volume's label. Docker removes no
    volume a container uses, so while this container exists its volume is the one the label
    is read from; `docker exec` in it fails once it is gone (#250 F18)."""
    out = compose("ps", "-q", "node-a", file=effective, capture=True).split()
    if len(out) != 1:
        raise GuardError(f"`compose ps` named {len(out)} node-a containers: {out!r}")
    return out[0]


def state_volume_labels() -> dict:
    """The labels of node-a's state volume (`{}` for none at all)."""
    name = STATE_NAME
    out = run("docker", "volume", "inspect", "--format", "{{json .Labels}}", name, capture=True)
    try:
        labels = json.loads(out)
    except ValueError:
        labels = ()
    if labels is None:  # what Docker prints for a volume with no labels
        labels = {}
    if not isinstance(labels, dict):
        raise GuardError(f"{name}'s labels came back as {out!r}")
    return labels


def state_volume_is_new(container: str) -> str | None:
    """The FIRST_INIT_LABEL nonce of node-a's state volume, if it has one: a volume whose first
    initialisation `up` may run while its PENDING_MARK exists (#250 F30). Read
    after `node_a_container`, so it describes the volume that container mounts (#250 F18).
    - FIRST_INIT_LABEL: `create_state_volume` made it.
    - Compose's labels without FIRST_INIT_LABEL: an older `up` made it, before the record
      existed (#250 F14), or an older checkout's `up` did.
    - Another Compose project's label, or none, on a volume of a stale resource list: never
      the project's (#250 F28).
    - No label at all: neither `up` nor Compose made it. It may be Docker's, made at the
      mount after a `purge` removed ours (#250 F17), or another's that `docker volume
      create` reused, as it does for an existing name on the same driver; nothing tells the
      two apart, so its origin is unknown and it is never removed (#250 F23).
    On any but the first two, `up` removes node-a's container (the one `node_a_container`
    named, by its id) and stops, leaving the volume as it is. The next `up`, `down` and
    `purge` refuse it by its labels (`ownership_refusals`) until it is removed by hand. On a
    first-init label `up` never writes, it removes the container too and stops, until a
    `purge`."""
    labels = state_volume_labels()
    owner = labels.get(OWNER_LABEL)
    if owner == PROJECT:
        nonce = labels.get(FIRST_INIT_LABEL)
        if nonce is None or (isinstance(nonce, str) and NONCE.fullmatch(nonce)):
            return nonce
        run("docker", "rm", "--force", container, capture=True)
        raise GuardError(
            f"{STATE_NAME}'s {FIRST_INIT_LABEL} label is {nonce!r}, not one `up` writes; "
            "node-a's container is removed: purge the PPE to start it afresh"
        )
    run("docker", "rm", "--force", container, capture=True)
    whose = f"belongs to {owner}" if owner else "has no Compose project label"
    raise GuardError(
        f"{STATE_NAME} {whose}, so it may be another's; node-a's container is removed and "
        f"the volume left as it is (if it is the PPE's, remove it with `docker volume rm "
        f"{STATE_NAME}` and run up again)"
    )


def endpoint_ok() -> str:
    """The Docker endpoint the commands use, once `check_endpoint` allows it. Pinned in
    DOCKER_HOST, so every later docker and Compose call goes to the daemon the guard checked
    and locked, whatever context is current by then (#250 F37)."""
    host = run(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", capture=True
    ).strip()
    check_endpoint(dict(os.environ), host)
    endpoint = os.environ.get("DOCKER_HOST") or host
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = endpoint
    return endpoint


# Fixed, not tempfile.gettempdir(): TMPDIR differs between sessions, and the lock must not.
LOCK_DIR = "/tmp"  # nosec B108 # a lock file only, opened read-only with O_NOFOLLOW
LOCK_WAIT = 900.0  # seconds a command waits for another's lock before it stops
_held: set[str] = set()  # the lock files this process holds (lifecycle_lock is reentrant)


def lock_path(daemon_id: str) -> str:
    """The daemon's lock file in LOCK_DIR, named for its ID, which every socket it listens
    on reports (#250 F35)."""
    digest = hashlib.sha256(daemon_id.encode()).hexdigest()[:16]
    return os.path.join(LOCK_DIR, f"seriatim-lock-ppe-{digest}")


def socket_access(sock: str) -> tuple[int, int]:
    """The Docker socket's group and read and write permissions, which the lock takes (F39)."""
    st = os.stat(sock)
    return st.st_gid, stat.S_IMODE(st.st_mode) & 0o666


def _open_lock(path: str, sock: str) -> int:
    """The lock file, opened read-only and non-blocking (a FIFO cannot hang it). One is made
    only where none exists, linked into place once it has the socket's group and mode (F38).
    A symlink, or anything but a regular file of that group (any, if the socket is open to
    all) with no wider access than the socket, is refused."""
    try:
        gid, mode = socket_access(sock)
        everyone = mode & 0o006 == 0o006
        if not os.path.lexists(path):
            fd, tmp = tempfile.mkstemp(dir=LOCK_DIR, prefix=".seriatim-lock-")
            try:
                if not everyone:
                    os.fchown(fd, -1, gid)
                os.fchmod(fd, mode)
                with contextlib.suppress(FileExistsError):  # another command's, made meanwhile
                    os.link(tmp, path)
            finally:
                os.close(fd)
                os.unlink(tmp)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as e:
        raise GuardError(f"cannot open the PPE lock {path}: {e}") from None
    st = os.fstat(fd)
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_mode & 0o777 & ~mode
        or (not everyone and st.st_gid != gid)
    ):
        os.close(fd)
        raise GuardError(
            f"the PPE lock {path} is not a regular file of {sock}'s group with no wider "
            "access; its owner or root must remove it"
        )
    return fd


@contextlib.contextmanager
def lifecycle_lock(endpoint: str):
    """Hold the daemon's PPE lock: one `up`, `down` or `purge` at a time on a Docker daemon,
    from any checkout or socket (#250 F35): the endpoint is a local socket, so every command
    on the daemon finds this file, named for its ID, in LOCK_DIR. An flock, so the kernel
    releases it however the command ends; a wait past LOCK_WAIT stops (F39). Reentrant."""
    if fcntl is None:
        raise GuardError("the PPE runs only where Docker listens on a unix socket")
    path = lock_path(run("docker", "info", "--format", "{{.ID}}", capture=True).strip())
    if path in _held:
        yield
        return
    fd = _open_lock(path, endpoint.removeprefix("unix://"))
    try:
        deadline: float | None = None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is None:
                    deadline = time.monotonic() + LOCK_WAIT
                    print("ppe: waiting for another ppe command", file=sys.stderr, flush=True)
                elif time.monotonic() > deadline:
                    raise GuardError(
                        f"another ppe command has held this daemon's PPE lock ({path}) for "
                        f"{LOCK_WAIT:g}s; run this once it ends"
                    ) from None
                time.sleep(0.2)
        _held.add(path)
        try:
            yield
        finally:
            _held.discard(path)
    finally:
        os.close(fd)  # releases the flock


def wait_for_ollama(timeout: float = READY_TIMEOUT) -> str:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{OLLAMA_URL}/api/version", timeout=5) as r:  # nosec B310 # fixed loopback URL
                return json.load(r)["version"]
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            if time.monotonic() > deadline:
                raise GuardError(
                    f"Ollama did not answer on {OLLAMA_URL} within {timeout:g}s"
                ) from None
            time.sleep(2)


def up(ci: bool) -> None:
    check_where(ci, dict(os.environ), socket.gethostname(), ALLOWED_HOST)
    with lifecycle_lock(endpoint_ok()):
        _up()


def _up() -> None:
    capture = DATA_DIR / "capture"
    node_toml = DATA_DIR / "config" / "node.toml"
    check_data_dirs(PPE_DIR, (DATA_DIR, DATA_DIR / "ollama", capture, DATA_DIR / "config"))
    check_key_files((node_toml, DATA_DIR / "keys.json"))
    # Created before rendering, so the bind sources resolve to paths that exist.
    (DATA_DIR / "ollama").mkdir(parents=True, exist_ok=True)
    capture.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "config").mkdir(parents=True, exist_ok=True)
    if node_toml.is_symlink() or not node_toml.is_file():
        # A key-less stand-in, so node-a's bind source exists when it is resolved. The keys
        # come only just before `compose up` (the module's docstring).
        _replace(node_toml, (PPE_DIR / "node.toml").read_bytes(), 0o644)
    config = resolve_binds(json.loads(compose("config", "--format", "json", capture=True)))
    problems = refusals(config) + ownership_refusals(config)
    if problems:
        raise GuardError("refusing to start:\n  - " + "\n  - ".join(problems))
    if STATE_NAME in existing("volume") and volume_device(STATE_NAME):
        # One made with a bind device before `refusals` refused it is reused as it is, so its
        # storage is checked too (#250 F33).
        raise GuardError(
            f"{STATE_NAME} has a bind device, {volume_device(STATE_NAME)}; node-a's state "
            "volume must use Docker's own storage: purge the PPE to start it afresh"
        )
    capture.chmod(0o777)  # tcpdump runs as root with no capability but NET_RAW/NET_ADMIN
    for vol in (config.get("volumes") or {}).values():
        # A bind device, resolved and checked inside ppe/data/, which a `purge` deleted: made
        # again, as Docker's local driver mounts only a device that exists (#250 F21).
        device = ((vol or {}).get("driver_opts") or {}).get("device")
        if device:
            try:
                Path(device).mkdir(parents=True, exist_ok=True)
            except OSError as e:  # a file at the path or above it (#250 F29)
                raise GuardError(f"bind device {device} cannot be a directory: {e}") from None
    effective, digest = write_checked(starting_config(config))
    try:
        print("ppe: the effective configuration passed the guard", flush=True)
        check_unchanged(effective, digest)
        # Last before `compose up`, so a refusal above leaves a running PPE's keys and
        # keys.json as they were.
        write_keys(PPE_DIR, DATA_DIR)
        # Recreated, so node-a reads the keys just written (it reads them only at its start);
        # orphans removed, so an older PPE's fwd-a doesn't outlive this file.
        create_state_volume(config)
        compose("up", "-d", "--wait", "--force-recreate", "--remove-orphans", file=effective)
        container = node_a_container(effective)
        nonce = state_volume_is_new(container)
        # A labelled volume is new only while its pending mark exists, so one emptied after its
        # first initialisation, or whose mark was pruned, keeps its lost state offline (#250
        # F30). The mark is daemon-wide, so an `up` from another checkout finishes a cut-short
        # first one (#250 F13).
        pending = pending_marks()
        new = nonce is not None and PENDING_MARK + nonce in pending
        # One exec checks the record and, with none, runs init-state and writes the record, so
        # the record lands in the volume init-state initialised (#250 F15). A new volume, or
        # one whose first initialisation was cut short, gets an online state, as an install
        # step does (SPEC REQ-19a; TD-slice-4c §9). init-state leaves a valid state file as it
        # is, so a state written by an `up` cut short before the record is only rechecked.
        # Nothing is rolled back on a failure: the next `up` finishes it (#250 F2).
        args = ("new" if new else "existing",)
        out = run("docker", "exec", container, *FIRST_INIT, *args, capture=True)
        lines = out.strip().splitlines()
        if not lines or lines[-1] not in ("kept", "initialised"):
            raise GuardError(f"the state volume's first-init step printed {out!r}")
        for line in lines[:-1]:
            print(f"ppe: {line}", flush=True)
        if new:
            # After the record, so the mark goes only once the initialisation has finished. An
            # `up` cut short between the two leaves the record, and the next `up` removes it.
            run("docker", "volume", "rm", "--force", PENDING_MARK + nonce, capture=True)
        if lines[-1] == "initialised":
            # node-a restarts, so its startup read finds the state. If this is cut short, the
            # next `up`'s forced recreate restarts it.
            compose("up", "-d", "--wait", "--force-recreate", "node-a", file=effective)
        print(f"ppe: Ollama {wait_for_ollama()} answers on {OLLAMA_URL}", flush=True)
        for model in MODELS:
            # Captured: the progress bars would fill the log. A failure still shows stderr.
            compose("exec", "-T", "ollama-a", "ollama", "pull", model, file=effective, capture=True)
            print(f"ppe: pulled {model}", flush=True)
    finally:
        shutil.rmtree(effective.parent, ignore_errors=True)
    print(f"ppe: up, with {', '.join(MODELS)}", flush=True)


def volume_device(name: str) -> str:
    """The bind device of an existing volume (`""` for none)."""
    out = run("docker", "volume", "inspect", "--format", "{{json .Options}}", name, capture=True)
    try:
        opts = json.loads(out)
    except ValueError:
        opts = ()
    if opts is None:  # a volume with no driver options
        opts = {}
    if not isinstance(opts, dict):
        raise GuardError(f"{name}'s options came back as {out!r}")
    return str(opts.get("device") or "")


def kept_devices(config: dict) -> list[str]:
    """Each existing named volume's bind device outside this checkout's ppe/data/: one another
    checkout's `up` made, which Docker's removal of the volume leaves, as `purge` deletes only
    this checkout's ppe/data/ (#250 F21)."""
    found = existing("volume")
    out = []
    for _, name in _named(config, "volumes"):
        device = volume_device(name) if name in found else ""
        if device and not _inside(device, DATA_DIR):
            out.append(f"{name}: {device}")
    return out


def checked_down(*flags: str) -> dict:
    """`compose down`, from the rendered configuration once no network or volume it would
    remove is outside the project's namespace or another project's. Returns the configuration.
    With `--volumes`, it first names the bind devices whose files it keeps (#250 F21)."""
    config = json.loads(compose("config", "--format", "json", capture=True))
    problems = namespace_refusals(config) + ownership_refusals(config)
    if problems:
        raise GuardError("refusing to remove:\n  - " + "\n  - ".join(problems))
    if "--volumes" in flags:
        for kept in kept_devices(config):
            print(
                f"ppe: keeping {kept}: another checkout's bind device, outside {DATA_DIR}; "
                "its files survive this purge (purge that checkout to reset them)",
                file=sys.stderr,
                flush=True,
            )
    effective, digest = write_checked(config)
    try:
        check_unchanged(effective, digest)
        compose("down", "--remove-orphans", *flags, file=effective)
    finally:
        shutil.rmtree(effective.parent, ignore_errors=True)
    return config


def down(ci: bool) -> None:
    check_where(ci, dict(os.environ), socket.gethostname(), ALLOWED_HOST)
    with lifecycle_lock(endpoint_ok()):
        checked_down()


def purge(ci: bool) -> None:
    check_where(ci, dict(os.environ), socket.gethostname(), ALLOWED_HOST)
    with lifecycle_lock(endpoint_ok()):
        _purge()


def _purge() -> None:
    config = checked_down("--volumes")
    # Compose only warns about a volume in use, and exits 0, so a volume left is reported
    # rather than taken for gone. A purge that failed stops there: ppe/data/ (the model cache)
    # goes only with the volumes, so a retried purge removes the lot (#250 F3).
    names = {name for _, name in _named(config, "volumes")} | {STATE_NAME}
    left = sorted(names & set(existing("volume")))
    if left:
        raise GuardError(
            f"volumes left after down (in use?): {', '.join(left)}; {DATA_DIR} is kept"
        )
    # The pending marks go once the state volume has (#250 F30): only the project's own marks
    # (`pending_marks`), never a volume the configuration declares, external or not (#250
    # F34), and none while a state volume exists again (an `up` overlapping this purge made
    # it, and its mark lets it finish its first initialisation).
    vols = (config.get("volumes") or {}).items()
    declared = {(v or {}).get("name") or f"{PROJECT}_{k}" for k, v in vols}
    if STATE_NAME not in existing("volume"):
        for name in sorted(pending_marks() - declared):
            run("docker", "volume", "rm", "--force", name, capture=True)
    try:
        shutil.rmtree(DATA_DIR)
    except FileNotFoundError:
        pass
    except PermissionError:
        raise GuardError(
            f"{DATA_DIR} holds files the containers wrote as root; remove it with "
            f"'sudo rm -rf {DATA_DIR}'"
        ) from None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        commands = {"up": up, "down": down, "purge": purge}
        if args[:1] and args[0] in commands and args[1:] in ([], ["--ci"]):
            commands[args[0]](ci=args[1:] == ["--ci"])
        else:
            print(__doc__.split("\n\n")[2], file=sys.stderr)
            return 2
    except GuardError as e:
        print(f"ppe: {e}", file=sys.stderr)
        return 1
    return 0
