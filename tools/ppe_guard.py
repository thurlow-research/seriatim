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
  (`seriatim-ppe_<key>`), or one by that name exists already with another Compose project's
  label, or none (`down` and `purge` check both too);
  a network driver is not the default `bridge`, or a network has `driver_opts`; a volume
  driver is not `local`, or its `driver_opts` are anything but a bind of a device in a
  directory of its own inside ppe/data/, overlapping no other volume's device, bind source
  or DATA_OWN entry (#250 F21, F27, F31); `state-a` has any `driver_opts` (#250 F33); a
  volume of this project's exists already with another driver or other driver options,
  which Compose would reuse unchecked (#250 F33, #285); a mount type is not bind, volume or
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
- ppe/data, or its ollama/, capture/, metrics/ or config/, is a symlink or resolves outside
  ppe/ (checked before anything is created, metrics/textfile/ included; capture/ and
  metrics/textfile/ are opened up only after the guard passes);
- a Docker endpoint (`DOCKER_HOST`, or the current Docker context) that is not a local unix
  socket.
`up` writes the configuration it checked, with the resolved bind sources, to a file of mode
0600 in a fresh private temporary directory, checks the file's hash again just before
`compose create`, and starts the PPE from that file. Docker therefore gets the real paths the
guard checked, not paths a symlink could redirect after the check. The file differs from the checked
configuration only in `state-a`: an external volume of the same name, which `up` itself
creates from the checked driver (`starting_config`).

**The admin state** (SPEC REQ-19a and §8.3, which give the rules in full; TD-slice-4c §9).
node-a's state directory is the named volume `state-a`, in Docker's own storage (#250 F32,
F33). `up` creates it with a first-init label and a pending mark (#250 F17, F19), and after
`compose create`, with no container started, one run with node-a's container's mounts (#250
F18) runs `seriatim-node init-state` and writes the record `.ppe-initialised` in the volume
(#250 F12-F15, F30) unless it is there; only then do the containers `up` checked start,
node-a's by its id (#284 F5), so no admin write races init-state (#284). `purge` deletes the
volume and the project's marks (#250 F34). Volumes not the project's are never taken (#250
F23, F24, F28).

**The lock** (#250 F35, F37, F39-F46). `up`, `down` and `purge` hold the daemon's PPE lock,
a running container (`lifecycle_lock`; SPEC §8.3), and pin the endpoint they checked.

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

The keys are written last, after the guard and the hash check, just before `compose create`: an
`up` refused by either changes neither file's keys, so a running PPE keeps the keys keys.json
holds. node.toml is written before keys.json. Each is written to a new temporary file beside it
and renamed over the old one, so a symlink left there is replaced, never followed, and a failed
write removes its temporary file and leaves the file it was to replace as it was. If keys.json
fails after node.toml was replaced, a running node-a still has the old keys (it reads them only
when it starts) and keys.json still holds them, so the two match until node-a next starts. `up`
recreates the containers (`compose create --force-recreate`), so node-a reads the new keys. An
`up` that fails part-way can leave the new keys in both files while an old node-a still runs on
the old ones; the next successful `up` repairs that, with new keys and recreated containers.
`--remove-orphans` removes containers of this project that the file no longer has (an older
PPE's fwd-a).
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
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import IO, cast

PPE_DIR = Path(__file__).resolve().parent.parent / "ppe"
COMPOSE_FILE = PPE_DIR / "compose.yaml"
DATA_DIR = PPE_DIR / "data"
DATA_OWN = ("ollama", "capture", "metrics", "config", "keys.json")  # what `up` writes in ppe/data/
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
# An empty volume made before the state volume with this nonce, and removed once its record
# is written: its first initialisation is still to finish (#250 F30; SPEC §8.3). It carries
# PENDING_LABEL, with the nonce, so `purge` removes only marks (#250 F34).
PENDING_MARK = f"{STATE_NAME}-first-init-"
PENDING_LABEL = "org.seriatim.ppe.first-init-pending"
INIT_STATE_ARGS = ("-m", "seriatim_node", "init-state")
FIRST_INIT_NAME = f"{PROJECT}-first-init"  # the one-off first-init container (#284)


def first_init_script(state_dir: str, init_args: tuple[str, ...]) -> str:
    """The program `up` runs with node-a's mounts, in one run, so the record lands in the volume
    init-state initialised and no other (#250 F15). Its argument is `new` for a volume `up`
    created and whose pending mark exists. It prints `kept` (the record is there) or
    `initialised` last; it exits nonzero, with the reason, on a record that is not a regular
    file (#250 F16), on a volume with no state and no pending mark (an older volume, #250 F14,
    or one whose first initialisation finished, #250 F30), or when init-state fails.
    init-state runs with the JSON object read from its standard input as its whole
    environment: node-a's, as its sidecar has it (#284 F7, F10). Nothing of it passes
    through this program's own environment, so no image default can join it and it adds
    nothing to the size of an environment (#284 F13, F14)."""
    return f"""\
import json, os, stat, subprocess, sys
env = json.loads(sys.stdin.read())
if not isinstance(env, dict) or not all(
    isinstance(k, str) and isinstance(v, str) for k, v in env.items()
):
    sys.exit("first-init: the environment on standard input is not an object of strings")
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
done = subprocess.run([sys.executable, *{init_args!r}], env=env)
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


# Run with the mounts of the node-a container `compose ps` named (#250 F18; first_init_run).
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
        "tmpfs",  # a fresh in-memory filesystem, no host path; state_mount_refusals checks it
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


def _depends_on(svc: dict) -> list[str]:
    """The services `svc`'s `depends_on` names, in its list or its mapping form."""
    deps = svc.get("depends_on") or []
    return [str(d) for d in deps] if isinstance(deps, (list, dict)) else []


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
        # `up` starts every service but node-a with `compose start`, which starts a service's
        # dependencies too: one on node-a would start node-a by Compose's own lookup, not by
        # the container id `up` checked (#284 F5).
        if name != "node-a" and (mode == "service:node-a" or "node-a" in _depends_on(svc)):
            out.append(f"{name}: depends on node-a, which `up` starts last, by its checked id")
        # node-a is outside `compose start --wait`'s selection, so Compose never sees its
        # dependencies' conditions: a service it waits on to exit successfully would be
        # waited for as one that stays running, and fail the wait once it exits (#284 F15),
        # and one it needs healthy would be accepted running when it has no health check, as
        # `--wait` accepts such a service, where Compose's own start refuses it (#284 F16).
        # Only service_started, which the wait does keep, is allowed.
        deps = svc.get("depends_on")
        if name == "node-a" and isinstance(deps, dict):
            for dep, how in sorted(deps.items()):
                cond = how.get("condition") if isinstance(how, dict) else None
                if cond not in (None, "service_started"):
                    out.append(
                        f"node-a: waits for {dep} to be {cond}; `up` starts node-a by its "
                        "checked id, outside Compose's wait, so only service_started is allowed"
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
    """A network or named volume whose rendered name is not `<project>_<key>`: `up` would
    reuse, and `down` remove, another project's. External ones are refused on their own."""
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
    step with node-a's mounts, so the two must be the same storage (#250 F32). Its tmpfs
    mounts use the `tmpfs` key, never a `volumes` entry, which `--volumes-from` cannot copy
    to the first-init step (#284); the key's targets count as mounts here too."""
    node_a = (config.get("services") or {}).get("node-a") or {}
    here = PurePosixPath(STATE_DIR)
    tmpfs = node_a.get("tmpfs") or []
    tmpfs = [tmpfs] if isinstance(tmpfs, str) else list(tmpfs)
    entries = list(node_a.get("volumes") or [])
    out = []
    if any(isinstance(v, dict) and v.get("type") == "tmpfs" for v in entries):
        out.append(
            "node-a: a tmpfs mount must use the `tmpfs` key, not `volumes`, which "
            "`docker run --volumes-from` cannot copy to the first-init step"
        )
    entries += [{"type": "tmpfs", "target": str(t).partition(":")[0]} for t in tmpfs]
    mounts = []
    for v in entries:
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
    if not ok:
        out.append(
            f"node-a: it must mount the volume {STATE_VOLUME}, writable and whole, at "
            f"{STATE_DIR}, and nothing else there or below it"
        )
    return out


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


def run(
    *cmd: str, capture: bool = False, until: float | None = None, input: str | None = None
) -> str:
    """Run `cmd`, stopping on failure, with `input`, if given, as its standard input (#284
    F13; an unbounded call only). `until`, a monotonic time, bounds it with its launch
    counted: once the launch returns, it is killed by then (a launch that stalls is not cut
    short), and given 30 seconds after the kill to exit (#287 F3, #292 F1)."""
    if until is None:
        r = subprocess.run(cmd, check=False, capture_output=capture, text=True, input=input)
        code, out, err = r.returncode, r.stdout, r.stderr
    else:
        pipe = subprocess.PIPE if capture else None
        assert input is None, "a bounded call takes no input"  # nosec B101 # a caller's slip
        proc = subprocess.Popen(cmd, stdout=pipe, stderr=pipe, text=True)
        try:
            out, err = proc.communicate(timeout=max(until - time.monotonic(), 0))
        except subprocess.TimeoutExpired:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.communicate(timeout=30)  # the reap, after the kill
            raise GuardError(f"{' '.join(cmd[:4])} ... ran past its limit") from None
        except BaseException:  # Ctrl-C, say: end the call too, as subprocess.run does
            proc.kill()
            raise
        code = proc.returncode
    if code != 0:
        detail = f": {err.strip()}" if capture and err else ""
        raise GuardError(f"{' '.join(cmd[:4])} ... exited {code}{detail}")
    return out if capture else ""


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
    """Create node-a's state volume if it is missing, with Compose's labels and
    FIRST_INIT_LABEL, so an `up` cut short before the record leaves a volume the next `up`
    finishes (#250 F14), and the checked driver, no `driver_opts` (#250 F19, F33). Its labels,
    read after `compose create`, decide what it is, not this call (#250 F23). Its pending mark
    is made first (#250 F30)."""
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
    """The checked configuration as `up` starts it: node-a's state volume external, by its
    name, so `compose create` fails on a missing one rather than make one unlabelled (#250 F17)."""
    config = copy.deepcopy(config)
    config.setdefault("volumes", {})[STATE_VOLUME] = {"external": True, "name": STATE_NAME}
    return config


def node_a_container(effective: Path) -> str:
    """The id of node-a's container, created and not started, read before the state volume's
    label. Docker removes no volume a container uses, even one not started, so while this
    container exists its volume is the one the label is read from; the first-init run, which
    takes its mounts from it, fails once it is gone (#250 F18)."""
    out = compose("ps", "--all", "-q", "node-a", file=effective, capture=True).split()
    if len(out) != 1:
        raise GuardError(f"`compose ps` named {len(out)} node-a containers: {out!r}")
    return out[0]


INSPECT_FORMAT = "\t".join(
    ("{{.Image}}", "{{.HostConfig.NanoCpus}}", "{{.HostConfig.Memory}}", "{{json .Config.Env}}")
)
LIVE_STATES = ("running", "restarting", "paused", "removing")  # docker ps's .State values
RUN_LABEL = "org.seriatim.ppe.first-init-run"  # on the first-init container, PROJECT its value
DIGITS = re.compile(r"[0-9]+")
FULL_ID = re.compile(r"[0-9a-f]{64}")  # a container id, as `--no-trunc` prints it


def clear_stale_first_init() -> None:
    """Remove a first-init container that is not running: one whose client was cut short
    between Docker's create and start never runs, so `--rm` never removes it, and its name
    would stop every later `up` (#284 F3). One still running, from an `up` killed while its
    step ran, stops this `up` rather than racing it; plain `docker rm` refuses one that has
    started meanwhile. A container of that name without RUN_LABEL is not the PPE's: it is
    never removed, and it stops this command, as a name proves nothing (#250 F23). The one
    removed is named by the id whose label and state were checked, so a container that took
    the name meanwhile is never removed in its place (#284 F6). The label comes as JSON, and
    the whole of it is compared, so a value holding a tab or a line break cannot pass for the
    PPE's (#284 F11)."""
    out = run(
        "docker", "ps", "--all", "--no-trunc", "--filter", f"name=^/?{FIRST_INIT_NAME}$",
        "--format", "{{.ID}}\t{{.State}}\t{{json (.Label " + f'"{RUN_LABEL}"' + ")}}",
        capture=True,
    )  # fmt: skip
    found = []
    for line in out.splitlines():
        if line.strip():
            cid, _, rest = line.partition("\t")
            state, _, label = rest.partition("\t")
            try:
                label = json.loads(label)
            except ValueError:
                label = None
            found.append((cid, state, label))
    if any(label != PROJECT or not FULL_ID.fullmatch(cid) for cid, _, label in found):
        raise GuardError(
            f"a container named {FIRST_INIT_NAME} exists that is not the PPE's first-init "
            "step; rename or remove it"
        )
    if any(state in LIVE_STATES for _, state, _ in found):
        raise GuardError(
            f"a first-init step is still running in {FIRST_INIT_NAME}, from an earlier `up`; "
            "run the command again once it has ended"
        )
    for cid, _, _ in found:
        run("docker", "rm", cid, capture=True)


def first_init_run(container: str, arg: str) -> tuple[tuple[str, ...], str]:
    """The one-off `docker run` of FIRST_INIT with node-a's mounts, image, environment and
    CPU and memory limits, taken from its container, which is created and not started, so no
    sidecar can write the state while init-state runs (#284; init-state is an install step
    for a stopped sidecar), and the step stays inside node-a's checked budget (#284 F1).
    `--volumes-from` names the container, so the run fails once it is gone (#250 F18). It has
    no network and no capabilities, and is removed when it ends. The image's entrypoint is
    cleared, as `docker exec` ignored it. Its fixed name means a second one, from an `up`
    that overlaps a killed one's still-running step, fails rather than racing it. Returned
    with the command: node-a's environment, as one JSON object, for the run's standard input
    (`-i`), never its arguments, where any process could read its values, and a malformed
    answer is never echoed (#284 F4). FIRST_INIT gives it to init-state as its whole
    environment, so any value Compose allows arrives as it is (#284 F7), with no line or
    size limit of an env file (#284 F10), nothing added to the size of an environment
    (#284 F13) and no image default mixed in (#284 F14)."""
    out = run("docker", "inspect", "--format", INSPECT_FORMAT, container, capture=True)
    fields = out.strip().split("\t")
    env = None
    if (
        len(fields) == 4
        and fields[0]
        and DIGITS.fullmatch(fields[1])
        and DIGITS.fullmatch(fields[2])
    ):
        with contextlib.suppress(ValueError):
            env = json.loads(fields[3])
    # A list here means the fields above were checked. An entry needs a name and a `=`; no
    # environment can hold a NUL.
    ok = isinstance(env, list) and all(
        isinstance(e, str) and e.find("=") > 0 and "\0" not in e for e in env
    )
    if not ok or not int(fields[1]) or not int(fields[2]):
        raise GuardError(
            f"node-a's container {container} was inspected as something other than an image, "
            "a CPU and a memory limit and an environment of NAME=value entries "
            f"({len(out)} characters, not shown: the environment may hold secrets)"
        )
    cmd = (
        "docker", "run", "--rm", "-i", "--name", FIRST_INIT_NAME,
        "--label", f"{RUN_LABEL}={PROJECT}", "--entrypoint", "",
        "--network", "none", "--cap-drop", "ALL",
        "--cpus", str(int(fields[1]) / 1e9), "--memory", fields[2],
        "--volumes-from", container, fields[0], *FIRST_INIT, arg,
    )  # fmt: skip
    # ASCII, so the run reads it whole in any locale its image has.
    return cmd, json.dumps(dict(e.split("=", 1) for e in env), ensure_ascii=True)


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
    """The FIRST_INIT_LABEL nonce of node-a's state volume, or None for an older `up`'s
    (#250 F14, F30); read after `node_a_container` (#250 F18). Any other volume, or a label
    `up` never writes, has an unknown origin: node-a's container is removed and `up` stops,
    leaving the volume (#250 F17, F23, F28)."""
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


LOCK_NAME = "seriatim-ppe-lock"  # the container that is the daemon's PPE lock while it runs
LOCK_WAIT = 900.0  # seconds a command waits for another's lock before it stops
LOCK_POLL = 1.0  # seconds between attempts
LOCK_STALE = 30.0  # seconds the lock's container may sit created or exited (a start cut short)
_held: list[subprocess.Popen[str]] = []  # the lock this process holds (reentrant)
LOCK_HELLO = "import sys; print('held', flush=True)"  # the lock's handshake (Python 3 only)
LOCK_RUN = ("--network", "none", "--cap-drop", "ALL", "--read-only")  # its container's limits
LOCK_TRIAL = 10.0  # seconds a trial of a cached image is given at least, if left (#288)
# node-a's python image, from the PPE's GHCR mirror (#333): the lock's pin must name it. A
# teardown tries cached images of it, and of Docker Hub's `python` (an older checkout's).
LOCK_REPO = "ghcr.io/thurlow-research/python"


LOCK_LINE = 4096  # characters kept of a client's first line, and of its stderr (#288 F7, F10)
LOCK_SETTLE = 1.0  # seconds a trial's client must keep running after `held`, stdin open (F9)


class _Client:
    """A started `_lock_client`: its process; its first line, read once `said` is set (none
    if its stdout failed first); the first LOCK_LINE characters of its stderr; and the two
    threads reading them, which read each stream to its end, so a client never blocks on a
    full pipe (#288 F7, F10), and then close it, so a reader that outlasts its grace still
    closes its pipe once that ends (#288 F16)."""

    def __init__(self, proc: subprocess.Popen[str]) -> None:
        self.proc, self.said, self.ended = proc, threading.Event(), False
        self.line: list[str] = []
        self.err: list[str] = []
        self.readers: list[threading.Thread] = []

    def read_out(self) -> None:
        stdout = cast(IO[str], self.proc.stdout)
        try:
            try:
                with contextlib.suppress(OSError, ValueError):  # a pipe we closed
                    self.line.append(stdout.readline(LOCK_LINE))
            finally:
                self.said.set()
            with contextlib.suppress(OSError, ValueError):
                while stdout.read(LOCK_LINE):  # the rest, unkept
                    pass
        finally:
            with contextlib.suppress(OSError):
                stdout.close()  # its reader closes it, at its end (#288 F16)

    def read_err(self) -> None:
        """Read by line, not by LOCK_LINE characters: a line is kept as soon as it is
        written, even while a helper process keeps the pipe open, where a read of a fixed
        size would wait for more, or the end, and keep nothing (#291)."""
        stderr, size = cast(IO[str], self.proc.stderr), 0
        try:
            with contextlib.suppress(OSError, ValueError):
                while chunk := stderr.readline(LOCK_LINE):
                    if size < LOCK_LINE:
                        self.err.append(chunk[: LOCK_LINE - size])
                    size += len(chunk)
        finally:
            with contextlib.suppress(OSError):
                stderr.close()  # its reader closes it, at its end (#288 F16)

    def error(self) -> str:
        """What it wrote to stderr (kept), once its readers are done: Docker's error."""
        return "".join(self.err).strip()

    def release(self) -> None:
        """End its stdin, as the lock's release does: the container then exits."""
        if (stdin := self.proc.stdin) is not None:
            with contextlib.suppress(OSError):
                stdin.close()


def _lock_client(name: str, image: str) -> _Client:
    """`docker run` of the lock's container, named `name`: the handshake, then a read of its
    stdin, our pipe, until that ends; in the lock's limits; its output read as UTF-8, any
    undecodable byte replaced, and its stderr read alongside, bounded. The lock and each
    trial of its image start it alike, so a trial proves what the lock needs (#288 F2, F6,
    F10). A Ctrl-C once it is launched, before or as its readers start, ends it too (#288
    F12)."""
    argv = ["docker", "run", "-i", "--rm", "--quiet", "--sig-proxy=false", "--name", name]
    argv += [*LOCK_RUN, image, "python", "-c", f"{LOCK_HELLO}; sys.stdin.read()"]
    pipe = subprocess.PIPE
    proc: subprocess.Popen[str] | None = None
    client: _Client | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        client = _Client(proc)
        for target in (client.read_out, client.read_err):
            reader = threading.Thread(target=target, daemon=True)
            client.readers.append(reader)
            reader.start()
    except BaseException:
        if proc is not None:  # launched: end it, whether or not its client was made (F12)
            _end(client if client is not None else _Client(proc))
        raise
    return client


def _close(client: _Client) -> None:
    """Close a client's pipes once it has ended or been killed: its stdin; its
    stdout and stderr by their readers, at their end (the kill ends our pipes), each given
    5 s more to stop, or here if their reader never started. An interrupted join still
    closes what it can (#288 F12, F16)."""
    proc = client.proc
    try:
        for reader in client.readers:
            if reader.ident is not None:  # started
                reader.join(5)
    finally:
        readers = [*client.readers, None, None][:2]  # None: never started
        streams = [proc.stdin] + [
            stream
            for stream, reader in zip((proc.stdout, proc.stderr), readers, strict=True)
            if reader is None or reader.ident is None
        ]
        for stream in streams:
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


def _end(client: _Client) -> None:
    """Kill a client if it is still running, reap it for up to 30 s after the kill, and
    close its pipes, even if the reap is interrupted (#288 F12); once only, so a Ctrl-C in
    the reap gives no second (#288 F14). A Ctrl-C before the kill is sent, as it is checked
    whether to kill, still sends it and reaps the client, then goes on (#288 F17). Every
    path that finishes with a client ends here."""
    if client.ended:
        return
    interrupted: BaseException | None = None
    try:
        try:
            running = client.proc.poll() is None
            if running:  # killed at once, with no wait before the kill (#287 F5)
                client.proc.kill()
        except BaseException as exc:  # before the kill was sent: send it still (#288 F17)
            interrupted, running = exc, True
            with contextlib.suppress(OSError):
                client.proc.kill()  # nothing, once it has been reaped
        client.ended = True  # killed, or reaped already: a Ctrl-C from here gives no second
        if running:
            with contextlib.suppress(subprocess.TimeoutExpired):
                client.proc.wait(timeout=30)  # the reap, after the kill: once only
        if interrupted is not None:
            raise interrupted
    finally:
        _close(client)


def _runs_the_lock(image: str, until: float, stalled: list[str]) -> bool:
    """Whether `image`, started as the lock is (`_lock_client`), gives the lock's handshake
    as its first line, read as `_take_lock` reads it, and then, its stdin ended as the lock's
    release ends it, exits 0 (#283: a cached Python 2 image cannot; #288 F1, F2, F6). Only a
    run that ends by `until`, a monotonic time its launch counts against, counts: one still
    going then, or ending after it, proves nothing (#288 F4, F11). A client still going is
    killed and reaped and its container left in `stalled`, for removal (#288 F5); the name
    is put there before the launch and taken out only once the client has ended by itself,
    so a Ctrl-C at any point leaves it named, and ends the client too (#288 F8, F12). After
    the handshake the client must keep running for LOCK_SETTLE, its stdin still open, as a
    held lock does: one that exits first would hold nothing (#288 F9). Only the first
    LOCK_LINE characters of the first line, and of stderr, are kept; the rest is read and
    dropped, as for the lock (#288 F7, F10)."""
    name = f"seriatim-ppe-trial-{secrets.token_hex(6)}"  # never the lock's own name
    stalled.append(name)
    client: _Client | None = None
    try:
        client = _lock_client(name, image)
        ended = _trial(client, until)
        if ended is None:  # still going at `until`
            _end(client)
            return False
        stalled.remove(name)
        _end(client)  # it has ended: only its pipes are left
        return ended
    except BaseException:  # a Ctrl-C, its ending too: end the client, if made (#288 F17)
        if client is not None:
            _end(client)
        raise


def _trial(client: _Client, until: float) -> bool | None:
    """`_runs_the_lock`'s verdict on a started client, None if it is still going at `until`."""
    proc = client.proc

    def left() -> float:
        return max(until - time.monotonic(), 0)

    if not client.said.wait(left()):
        return None
    held = client.line == ["held\n"]
    if held:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=min(LOCK_SETTLE, left()))
            return False  # it ended with its stdin open: it holds no lock (#288 F9)
    client.release()  # the lock's release: the container then exits
    try:
        proc.wait(timeout=left())
    except subprocess.TimeoutExpired:
        return None
    return held and proc.returncode == 0 and time.monotonic() <= until  # #288 F11


def lock_image() -> str:
    """The lock's image: node-a's rendered digest pin (#250 F44) if Docker has it; else the
    first local image of LOCK_REPO, or of Docker Hub's `python` as an older checkout's node-a
    pulled it (#333), whose trial run, started as the lock is, gives the lock's
    handshake, keeps running LOCK_SETTLE with its stdin open, and then, released, exits 0
    within its share (`_runs_the_lock`), so a teardown needs no registry (#250 F43; `--all`
    lists one cached by digest alone; #283; #288 F1, F6, F9, F11); else the pin, pulled.
    The trials share one
    LOCK_STALE limit, each given an equal share of what is left of it but at least
    LOCK_TRIAL of it, so a stalled image leaves time for those after it (#288 F4) and a
    slow first start still has time to end; none starts past the limit. Then a removal of
    the containers of trials that stalled, or were interrupted, is tried, in LOCK_STALE
    (#288 F5); its failure (Docker's error, a failed launch, an undecodable error) changes
    neither the image chosen nor an exception already raised (#290)."""
    config = json.loads(compose("config", "--format", "json", capture=True))
    pin = str(((config.get("services") or {}).get("node-a") or {}).get("image"))
    if not re.fullmatch(rf"{re.escape(LOCK_REPO)}:\S+@sha256:[0-9a-f]{{64}}", pin):
        raise GuardError(
            f"node-a's image {pin!r} is no digest-pinned {LOCK_REPO} image for the lock"
        )
    with contextlib.suppress(GuardError):
        run("docker", "image", "inspect", "-f", "{{.Id}}", pin, capture=True)
        return pin
    # Two reference filters match either repository, as the one positional name matched one.
    filters = ("--filter", f"reference={LOCK_REPO}", "--filter", "reference=python")
    listing = ("docker", "image", "ls", "--all", "-q", "--no-trunc", *filters)
    local = list(dict.fromkeys(run(*listing, capture=True).split()))  # an id once per tag
    until = time.monotonic() + LOCK_STALE
    stalled: list[str] = []
    try:
        for i, image in enumerate(local):
            if (now := time.monotonic()) >= until:
                break  # no trial starts past the limit (#288 F4)
            share = max((until - now) / (len(local) - i), min(until - now, LOCK_TRIAL))
            if _runs_the_lock(image, now + share, stalled):
                return image
        return pin
    finally:
        if stalled:  # its client killed, a trial's container may still run (#288 F5)
            rm = ("docker", "rm", "-f", *stalled)
            # Best effort: gone already, the daemon stalled, Docker not launched (OSError) or
            # its error undecodable (ValueError) leaves the image chosen, or the exception in
            # flight, as it was (#290)
            with contextlib.suppress(GuardError, OSError, ValueError):
                run(*rm, capture=True, until=time.monotonic() + LOCK_STALE)


def _take_lock(image: str, until: float) -> subprocess.Popen[str] | str:
    """Start the lock's container: the process if it holds the lock, else Docker's error.
    Its stdin is our pipe and it takes no signals, so it goes once we end (SPEC §8.3). A
    client still starting at `until` (a monotonic time) is killed (#250 F46), and one that
    says `held` after it, its start having run late, is let go (#282). One that says `held`
    but has already ended holds nothing, and fails the attempt (#288 F9). Docker's error is
    read alongside, its readers given 5 s more each once the client has ended (#288 F10)."""
    late = f"its container {LOCK_NAME} did not start within the wait for it"
    client: _Client | None = None
    try:
        client = _lock_client(LOCK_NAME, image)
        proc = client.proc
        if not client.said.wait(max(until - time.monotonic(), 0)):  # the time left (#282)
            _end(client)
            return late
        held = client.line == ["held\n"]
        if held and time.monotonic() > until:  # held too late: let it go (#282)
            client.release()  # its end removes the container
            _end(client)  # killed at once, no wait first (#287 F5); once only (#288 F14)
            return f"its container {LOCK_NAME} took it after the wait for it, so it was let go"
        if held and proc.poll() is None:
            return proc
        if held:  # it said `held` and ended, its stdin still open: it holds nothing (#288 F9)
            _end(client)
            return f"its container {LOCK_NAME} ended as it took it, so it holds nothing"
        client.release()  # another line: no lock to hold, so let it end (#288 F15)
        try:  # Docker's error, given only the time left (#250 F46, #287 F4)
            proc.wait(timeout=max(until - time.monotonic(), 0))
        except subprocess.TimeoutExpired:  # past the limit, or exited as it came (timeout 0)
            _end(client)
            return client.error() or late  # Docker's error, if it gave one by then
        _end(client)
        return client.error() or _no_error(client)  # never blank (#291)
    except BaseException:  # a Ctrl-C: end the client too, if it was made (#288 F12)
        if client is not None:
            _end(client)
        raise


class _NoError(str):
    """A reason the guard gave, not Docker's error: whatever it quotes, it never reads as
    the lock in use, so it never starts a wait for a lock that may be free (#293 F1)."""


def _no_error(client: _Client) -> _NoError:
    """Why an attempt that ended without the lock failed, when no error from Docker was read
    by the end of its readers' grace: a helper process can keep stderr open past the
    client's exit, so its reader has not returned what was written (#291). Names the lock,
    the Docker client's exit status (the `docker run` process, which may end before any
    container is made: #293 F2) and, if its first line has any text once its leading and
    trailing whitespace is stripped, up to the first 200 characters of that text (#293 F4)."""
    first = "".join(client.line).strip()
    said = f", its first line {first[:200]!r}," if first else ""
    return _NoError(
        f"the Docker client starting its container {LOCK_NAME} exited "
        f"{client.proc.poll()}{said} without taking it, and no error from Docker was read "
        "in time"
    )


def _lock_state(until: float) -> str:
    """The lock container's status, or "" once it is gone (or past `until`, a monotonic
    time its launch counts against: #250 F46, #287 F3)."""
    try:
        status = "{{.State.Status}}"
        argv = ("docker", "container", "inspect", "-f", status, LOCK_NAME)
        return run(*argv, capture=True, until=until)
    except GuardError:
        return ""


def lock_kept() -> None:
    """Stop if the lock this process holds has ended: its container stopped or removed
    outside the guard, so another ppe command may overlap this one (#250 F42)."""
    if _held and _held[0].poll() is not None:
        raise GuardError(
            f"the PPE lock's container {LOCK_NAME} ended during this command (stopped or "
            "removed outside the guard), so another ppe command may have overlapped it"
        )


@contextlib.contextmanager
def lifecycle_lock():
    """Hold the daemon's PPE lock, the one running LOCK_NAME container: one `up`, `down` or
    `purge` at a time on a daemon (#250 F35, F39-F41; SPEC §8.3). Reentrant."""
    if _held:
        yield
        return
    stuck: float | None = None  # since when the container has not been running
    waiting = False
    image = lock_image()  # once: a wait's retries all start the same image
    deadline = time.monotonic() + LOCK_WAIT  # bounds each attempt and look too (#250 F46)

    def left(now: float) -> float:  # the wait left at `now`, but at least LOCK_STALE
        return max(deadline - now, LOCK_STALE)

    def overdue(now: float) -> None:
        if now >= deadline:
            raise GuardError(
                f"another ppe command has held this daemon's PPE lock ({LOCK_NAME}) for "
                f"{LOCK_WAIT:g}s; run this once it ends"
            )

    while True:
        now = time.monotonic()
        overdue(now)  # no attempt past it, after a late look or the last poll (#282)
        if not isinstance(got := _take_lock(image, now + left(now)), str):
            break  # held by `now + left(now)`: the deadline, or LOCK_STALE after (#282)
        if isinstance(got, _NoError) or "is already in use" not in got:  # #293 F1
            raise GuardError(f"cannot take the PPE lock: {got}")
        now = time.monotonic()
        overdue(now)  # no look past it, and the look is timed from this checked reading
        state = _lock_state(now + left(now)).strip()  # its launch included (#287 F3)
        seen = time.monotonic()  # after the look (#250 F47)
        if state not in ("created", "exited", "dead"):  # not a start cut short
            stuck = None
        elif stuck is None:
            stuck = seen
        elif seen - stuck > LOCK_STALE:
            raise GuardError(
                f"the PPE lock's container {LOCK_NAME} exists but is not running; if no ppe "
                f"command is running, remove it with `docker rm {LOCK_NAME}`"
            )
        if not waiting:
            waiting = True
            print("ppe: waiting for another ppe command", file=sys.stderr, flush=True)
        time.sleep(min(LOCK_POLL, max(deadline - seen, 0)))
    _held.append(got)
    try:
        lock_kept()  # one that has ended already holds nothing: no command runs (#288 F9)
        yield
        lock_kept()
    finally:
        _held.clear()
        cast(IO[str], got.stdin).close()  # the container reads end-of-file and is removed
        with contextlib.suppress(subprocess.TimeoutExpired):
            got.wait(timeout=30)


def wait_for_ollama(timeout: float = READY_TIMEOUT) -> str:
    """Ollama's version, answered within `timeout`. The clock is read after each attempt, not
    before it, so an answer received after the deadline is late and stops `up`, as
    `wait_started`'s does (#298), whenever its request started. Each request's socket
    operations time out at 5 s, which does not bound the request as a whole."""
    deadline = time.monotonic() + timeout
    while True:
        answered = False
        try:
            with urllib.request.urlopen(f"{OLLAMA_URL}/api/version", timeout=5) as r:  # nosec B310 # fixed loopback URL
                version = json.load(r)["version"]
            answered = True
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            pass
        if time.monotonic() > deadline:
            raise GuardError(f"Ollama did not answer on {OLLAMA_URL} within {timeout:g}s")
        if answered:
            return version
        time.sleep(2)


STARTED_FORMAT = "{{.State.Status}}\t{{if .State.Health}}{{.State.Health.Status}}{{end}}"


def wait_started(container: str, timeout: float = READY_TIMEOUT) -> None:
    """Wait, as `compose up --wait` did, for node-a's container, by the id `up` checked, to be
    running and, if its image has a health check, healthy (#284 F9). One that has stopped,
    is unhealthy or is still not ready at `timeout` stops `up`, and so does an inspect the
    daemon stalls. A health check disabled (`NONE`) gives no health state, as no check.
    Ready means seen ready by the deadline: an inspect that returns a ready state after it
    (its subprocess deadline is the wait's end plus 30 s) is too late and stops `up` too,
    even if the container was ready earlier (#298)."""
    deadline = time.monotonic() + timeout
    while True:
        out = run(
            "docker", "inspect", "--format", STARTED_FORMAT, container,
            capture=True, until=deadline + 30,
        )  # fmt: skip
        status, _, health = out.rstrip("\r\n").partition("\t")
        state = " ".join(s for s in (status, health) if s) or "unknown"
        if status not in ("running", "restarting") or health == "unhealthy":
            raise GuardError(f"node-a's container {container} is {state}, not ready")
        late = time.monotonic() > deadline  # checked before a ready answer is taken (#298)
        if status == "running" and health in ("", "healthy"):
            if not late:
                return
            raise GuardError(
                f"node-a's container {container} was not ready in {timeout:g}s: "
                f"the inspect returned {state} only after the deadline"
            )
        if late:
            raise GuardError(
                f"node-a's container {container} was not ready in {timeout:g}s: {state}"
            )
        time.sleep(2)


def up(ci: bool) -> None:
    check_where(ci, dict(os.environ), socket.gethostname(), ALLOWED_HOST)
    endpoint_ok()
    with lifecycle_lock():
        _up()


def check_compose_start_wait() -> None:
    """Refuse a Compose whose `start` has no `--wait` (v2.40.3 has none), before any change.

    `up` starts the services with `compose start --wait`, after the keys are rotated and the
    containers recreated; without this check, such a Compose fails only then (#284 F17).
    """
    out = run("docker", "compose", "start", "--help", capture=True)
    if not re.search(r"(?m)^\s*--wait(?=\s|$)", out):  # not --wait-timeout alone
        try:
            version = run("docker", "compose", "version", "--short", capture=True).strip()
        except GuardError:  # the refusal still says why
            version = ""
        raise GuardError(
            f"Docker Compose {version or '(version unknown)'} has no `compose start --wait`, "
            "which `up` needs: update Compose; nothing was changed"
        )


def _up() -> None:
    check_compose_start_wait()
    capture = DATA_DIR / "capture"
    metrics = DATA_DIR / "metrics"
    textfile = metrics / "textfile"
    node_toml = DATA_DIR / "config" / "node.toml"
    own_dirs = (DATA_DIR / "ollama", capture, metrics, textfile, DATA_DIR / "config")
    check_data_dirs(PPE_DIR, (DATA_DIR, *own_dirs))
    check_key_files((node_toml, DATA_DIR / "keys.json"))
    # Created before rendering, so the bind sources resolve to paths that exist.
    (DATA_DIR / "ollama").mkdir(parents=True, exist_ok=True)
    capture.mkdir(parents=True, exist_ok=True)
    textfile.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "config").mkdir(parents=True, exist_ok=True)
    if node_toml.is_symlink() or not node_toml.is_file():
        # A key-less stand-in, so node-a's bind source exists when it is resolved. The keys
        # come only just before `compose create` (the module's docstring).
        _replace(node_toml, (PPE_DIR / "node.toml").read_bytes(), 0o644)
    config = resolve_binds(json.loads(compose("config", "--format", "json", capture=True)))
    problems = refusals(config) + ownership_refusals(config) + reused_volume_refusals(config)
    if problems:
        raise GuardError("refusing to start:\n  - " + "\n  - ".join(problems))
    capture.chmod(0o777)  # tcpdump runs as root with no capability but NET_RAW/NET_ADMIN
    # node-a runs as root with no capability, so as any other user: textfile/ is writable by
    # all, inside a parent only this account can enter. The bind mount reaches textfile/
    # without passing through the parent, so no other local account can.
    metrics.chmod(0o700)
    textfile.chmod(0o777)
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
        # Last before `compose create`, so a refusal above leaves a running PPE's keys and
        # keys.json as they were.
        write_keys(PPE_DIR, DATA_DIR)
        create_state_volume(config)
        # Created, not started: no sidecar runs, so none can write the state, until the first
        # initialisation below has finished (#284). Recreated, so node-a reads the keys just
        # written (it reads them only at its start); orphans removed, so an older PPE's fwd-a
        # doesn't outlive this file.
        compose("create", "--force-recreate", "--remove-orphans", file=effective)
        container = node_a_container(effective)
        nonce = state_volume_is_new(container)
        # A labelled volume is new only while its pending mark exists, so one emptied after its
        # first initialisation, or whose mark was pruned, keeps its lost state offline (#250
        # F30). The mark is daemon-wide, so an `up` from another checkout finishes a cut-short
        # first one (#250 F13).
        pending = pending_marks()
        new = nonce is not None and PENDING_MARK + nonce in pending
        # One run, with node-a's mounts and its sidecar not started, checks the record and,
        # with none, runs init-state and writes the record, so the record lands in the volume
        # init-state initialised (#250 F15) and no admin write can land between init-state's
        # check and its write (#284). A new volume, or one whose first initialisation was cut
        # short, gets an online state, as an install step does (SPEC REQ-19a; TD-slice-4c §9).
        # init-state leaves a valid state file as it is, so a state written by an `up` cut
        # short before the record is only rechecked. Nothing is rolled back on a failure: the
        # next `up` finishes it (#250 F2).
        args = "new" if new else "existing"
        clear_stale_first_init()
        cmd, env = first_init_run(container, args)
        out = run(*cmd, capture=True, input=env)
        lines = out.strip().splitlines()
        if not lines or lines[-1] not in ("kept", "initialised"):
            raise GuardError(f"the state volume's first-init step printed {out!r}")
        for line in lines[:-1]:
            print(f"ppe: {line}", flush=True)
        if new:
            # After the record, so the mark goes only once the initialisation has finished. An
            # `up` cut short between the two leaves the record, and the next `up` removes it.
            run("docker", "volume", "rm", "--force", PENDING_MARK + nonce, capture=True)
        # The containers just created start now, node-a's sidecar reading the state that is
        # there. If this is cut short, the next `up` recreates them. `compose start`, unlike
        # `up`, makes none, and starts every service but node-a, whose network namespace is
        # ollama-a's, so that one comes first. node-a's starts by the id checked above, never
        # by a fresh lookup that could find a replacement, so no sidecar starts on a volume
        # nothing checked; with that container gone, `up` stops (#284 F5). With no other
        # service there is no `compose start` at all, as one naming none starts the whole
        # project, node-a too, by a fresh lookup (#284 F5). node-a is then waited for, by the
        # same id, as `compose up --wait` did (#284 F9).
        others = sorted(set(config["services"]) - {"node-a"})
        if others:
            compose("start", "--wait", *others, file=effective)
        try:
            run("docker", "start", container, capture=True)
        except GuardError as e:
            raise GuardError(
                f"node-a's container {container}, checked above, did not start (gone, "
                f"replaced, or refused by Docker): {e}"
            ) from None
        wait_started(container)
        print(f"ppe: Ollama {wait_for_ollama()} answers on {OLLAMA_URL}", flush=True)
        for model in MODELS:
            # Captured: the progress bars would fill the log. A failure still shows stderr.
            compose("exec", "-T", "ollama-a", "ollama", "pull", model, file=effective, capture=True)
            print(f"ppe: pulled {model}", flush=True)
    finally:
        shutil.rmtree(effective.parent, ignore_errors=True)
    print(f"ppe: up, with {', '.join(MODELS)}", flush=True)


def volume_options(name: str) -> dict:
    """The driver options of an existing volume (`{}` for none)."""
    out = run("docker", "volume", "inspect", "--format", "{{json .Options}}", name, capture=True)
    try:
        opts = json.loads(out)
    except ValueError:
        raise GuardError(f"{name}'s options came back as unreadable JSON") from None
    if opts is None:  # a volume with no driver options
        opts = {}
    if not isinstance(opts, dict):
        # Only the kind: the options may hold a mount password (#285 F1).
        raise GuardError(f"{name}'s options came back as a JSON {type(opts).__name__}")
    return opts


def volume_driver(name: str) -> str:
    """The driver of an existing volume."""
    return run("docker", "volume", "inspect", "--format", "{{.Driver}}", name, capture=True).strip()


def reused_volume_refusals(config: dict) -> list[str]:
    """A named volume of this project that exists already with a driver or driver options
    other than the checked ones (#285).

    Compose reuses an existing volume as it is: it keeps one whose configuration differs
    when recreation is declined, and one with no configuration hash. Its storage is then
    whatever an older configuration gave it, which `refusals` never saw: a bind device that
    overlaps a current bind source or another volume's device, or, for `state-a`, any device
    at all (#250 F33). So a reused volume must have exactly the checked driver and options.
    The device is compared as Docker stores it, unresolved, against the checked real path:
    one named through a symlink would follow the link when Docker mounts it, wherever it
    points then. Nothing is removed: the operator decides what its storage holds. Another
    owner's volume is `ownership_refusals`'.
    """
    found = existing("volume")
    declared = config.get("volumes") or {}
    out = []
    for key, name in _named(config, "volumes"):
        if found.get(name) != PROJECT:
            continue
        vol = declared.get(key) or {}
        want = (
            vol.get("driver") or "local",
            {k: str(v) for k, v in (vol.get("driver_opts") or {}).items()},
        )
        opts = volume_options(name)
        have = (volume_driver(name), {str(k): str(v) for k, v in opts.items()})
        if have != want:
            out.append(
                f"volume {key}: {name} {_reuse_mismatch(have, want)}{_rm_advice(name, *have)}"
            )
    return out


def _reuse_mismatch(have: tuple[str, dict], want: tuple[str, dict]) -> str:
    """What differs, naming the options but never their values, which may hold a mount
    password (#285 F1). Driver names are no secret."""
    differ = sorted(k for k in have[1].keys() | want[1].keys() if have[1].get(k) != want[1].get(k))
    what = [f"driver {have[0]}, not the checked {want[0]}"] if have[0] != want[0] else []
    if differ:
        what.append(f"driver options that differ from the checked ones in {', '.join(differ)}")
    return "exists already with " + " and ".join(what) + ", and Compose would reuse it as it is"


_WINDOWS = os.name == "nt"  # a name, so the tests can run the guard as a Windows CLI


def _is_bind(driver: str, opts: dict) -> bool:
    """Whether a stored volume is proof of a bind of a local path. The PPE runs on a Linux
    Docker daemon, and the daemon, not this process, reads the stored options: its local
    driver takes `bind` or `rbind` among the `o` values, ignores the stored filesystem type
    for a bind, and reads the device as a POSIX path (#366). So the test follows the daemon's
    semantics on every host: driver `local`, a `bind` or `rbind` flag, no `remount`, and a
    device that starts with `/`. Docker's Windows local driver refuses options, and a Windows
    CLI may face either daemon with a path this process cannot probe, so a guard run on
    Windows proves no bind and names every device-bearing volume by name alone. The test is
    conservative, because a wrong yes tells the operator the files survive or prints a
    network share (#353 F1, F2): a device that is not a plain absolute path (the `none`
    placeholder, which Moby treats as a remount request and which leaves the data in Docker's
    own directory, a `host:/path` share, a relative name, a drive letter, a backslash) is no
    proof, and nor is a `remount` flag. A colon inside an absolute path is ordinary."""
    flags = set(str(opts.get("o", "")).split(","))
    if driver != "local" or not ({"bind", "rbind"} & flags) or "remount" in flags:
        return False  # settled by the stored driver and flags, before any path is probed
    if _WINDOWS:
        return False
    device = str(opts.get("device") or "")
    if device[:1] != "/":
        return False
    # Exactly two leading slashes may name a share. Moby can rewrite a CIFS or NFS device, so
    # the stored label decides what a successful lookup here proves: only the `none` label (or
    # none) with a directory that exists here is a local bind, which Linux resolves as `/x`.
    # Anything else with two slashes stays name-only (#354 F2, F3, F5). Three or more leading
    # slashes are the one root, and a colon is an ordinary path character (#354 F1).
    if device.startswith("//") and not device.startswith("///"):
        return str(opts.get("type") or "none") == "none" and os.path.isdir(device)
    return True


def _rm_advice(name: str, driver: str, opts: dict) -> str:
    """How to have the volume made again. Removing a bind-backed volume keeps its device's
    files; removing any other (Docker's own storage, another driver's, or unknown) may delete
    what it holds, so that is saved first (#285 F2)."""
    rm = f"`docker volume rm {name}`"
    if _is_bind(driver, opts):
        return (
            f"; after `ppe/ppe down`, remove it with {rm}, which keeps the files at its bind "
            "device, to have it made again from the configuration"
        )
    return (
        f"; it is no proven bind of a device, so {rm} may delete what it holds: "
        "after `ppe/ppe down`, "
        "copy out anything to keep (for example from a one-off container that mounts it), "
        f"then remove it with {rm} to have it made again from the configuration"
    )


def kept_devices(config: dict) -> tuple[list[str], list[str]]:
    """What `purge` does to each existing named volume: the bind devices it leaves, when they
    are not inside ppe/data/ (#250 F21), as `name: device`; and every volume that has a device
    but is no bind, by name alone (no path check, since such a device is no path), because its
    stored options may hold a mount password or name a host (#353). A volume with no device is
    not named."""
    found = existing("volume")
    kept, other = [], []
    for _, name in _named(config, "volumes"):
        if name not in found:
            continue
        opts = volume_options(name)
        device = str(opts.get("device") or "")
        if _is_bind(volume_driver(name), opts):
            if not _inside(device, DATA_DIR):
                kept.append(f"{name}: {device}")
        elif device:
            other.append(name)
    return kept, other


def checked_down(*flags: str) -> dict:
    """`compose down`, from the rendered configuration once no network or volume it would
    remove is outside the project's namespace or another project's. Returns the configuration.
    With `--volumes`, it first names the bind devices whose files it keeps (#250 F21) and, by
    name alone, each volume with a stored device that is not a proven local bind (#353)."""
    config = json.loads(compose("config", "--format", "json", capture=True))
    problems = namespace_refusals(config) + ownership_refusals(config)
    if problems:
        raise GuardError("refusing to remove:\n  - " + "\n  - ".join(problems))
    if "--volumes" in flags:
        binds, other = kept_devices(config)
        for name in other:
            print(
                f"ppe: removing {name}, which is no proven bind of a device: its removal may "
                "delete "
                "what it holds",
                file=sys.stderr,
                flush=True,
            )
        for kept in binds:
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
    endpoint_ok()
    with lifecycle_lock():
        checked_down()


def purge(ci: bool) -> None:
    check_where(ci, dict(os.environ), socket.gethostname(), ALLOWED_HOST)
    endpoint_ok()
    with lifecycle_lock():
        _purge()


def _purge() -> None:
    # A first-init container left unstarted holds the state volume, which is not Compose's to
    # remove, so the volume would stay; one still running stops the purge (#284).
    clear_stale_first_init()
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
    # it, and its mark lets it finish its first initialisation). The marks are listed before
    # the lock is checked, so a mark an `up` makes once this lock is lost is never removed,
    # and neither is ppe/data/ (#250 F42).
    vols = (config.get("volumes") or {}).items()
    declared = {(v or {}).get("name") or f"{PROJECT}_{k}" for k, v in vols}
    marks = sorted(pending_marks() - declared)
    if STATE_NAME not in existing("volume"):
        lock_kept()
        for name in marks:
            run("docker", "volume", "rm", "--force", name, capture=True)
    lock_kept()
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
