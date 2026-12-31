"""Tests for the PPE guard, tools/ppe_guard.py behind ppe/ppe (SPEC §8.3; ADR-001 §10 S0b).

Every refusal in §8.3 has a case. Each starts from a configuration that passes and changes
one thing, so a refusal can't come from an unrelated rule. The cases marked #28 are the
forms the earlier denylist let through (issue #28, items 1-5).
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import types
from pathlib import Path, PurePosixPath

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ppe_guard", ROOT / "tools/ppe_guard.py")
g = importlib.util.module_from_spec(_spec)
sys.modules["ppe_guard"] = g
_spec.loader.exec_module(g)
TAKE_LOCK = g._take_lock  # the real one, which the `isolated` fixture replaces

GIB = 1024**3
ANY_ADDRESS = ".".join(["0"] * 4)  # built at run time: a literal trips Bandit B104


def svc(cpus="1", memory=str(GIB), **extra) -> dict:
    """A service as `docker compose config` renders it, with these limits."""
    return {
        "image": "example/image@sha256:" + "0" * 64,
        "command": None,
        "entrypoint": None,
        "deploy": {"resources": {"limits": {"cpus": cpus, "memory": memory}}, "placement": {}},
        **extra,
    }


@pytest.fixture(autouse=True)
def _linux_guard(monkeypatch):
    """The bind rules are the Linux daemon's (#366): run them as a POSIX CLI, on any host,
    except where a test sets `_WINDOWS` itself."""
    monkeypatch.setattr(g, "_WINDOWS", False)


@pytest.fixture
def ppe(tmp_path) -> Path:
    d = tmp_path / "ppe"
    (d / "data").mkdir(parents=True)
    return d


STATE_MOUNT = {"type": "volume", "source": "state-a", "target": "/var/lib/seriatim", "volume": {}}


@pytest.fixture
def good(ppe) -> dict:
    """The shape of the real effective configuration, which passes."""
    return {
        "name": "seriatim-ppe",
        "services": {
            "ollama-a": svc(
                "2.75",
                str(5 * GIB - GIB // 8),
                environment={"OLLAMA_HOST": "127.0.0.1:11435"},
                networks={"default": None},
                ports=[{"host_ip": "127.0.0.1", "target": 11434, "published": "11434"}],
                volumes=[{"type": "bind", "source": str(ppe / "data/ollama"), "target": "/m"}],
            ),
            "cap-a": svc(
                0.5,
                str(GIB // 2),
                network_mode="service:ollama-a",
                cap_add=["NET_RAW", "NET_ADMIN"],
                cap_drop=["ALL"],
                depends_on={"ollama-a": {"condition": "service_started", "required": True}},
            ),
            "dbg-a": svc(0.25, str(GIB // 8), network_mode="service:ollama-a", cap_drop=["ALL"]),
            "node-a": svc(
                0.25,
                str(GIB // 8),
                network_mode="service:ollama-a",
                volumes=[STATE_MOUNT],
            ),
        },
        "networks": {"default": {"name": "seriatim-ppe_default"}},
        "volumes": {"cache": {}, "state-a": {}},
    }


def refused(config: dict, ppe: Path) -> list[str]:
    return g.refusals(config, ppe)


def test_the_good_configuration_passes(good, ppe):
    assert refused(good, ppe) == []


def test_limits_exactly_at_the_maximum_pass(good, ppe):
    good["services"]["ollama-a"] = svc("3", str(5 * GIB + GIB // 4))
    assert refused(good, ppe) == []


def change(good: dict, edit) -> dict:
    config = copy.deepcopy(good)
    edit(config)
    return config


S = "services"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        # A sum of per-service limits above 4 CPUs or 6 GiB.
        (lambda c: c[S]["ollama-a"].update(svc("3.5")), "the CPU limits sum to 4.5, above 4"),
        (
            lambda c: c[S]["ollama-a"].update(svc("3", str(6 * GIB))),
            "the memory limits sum to 6.75 GiB, above 6 GiB",
        ),
        (lambda c: c[S].update({"extra": svc("1")}), "the CPU limits sum to 4.75, above 4"),
        # The tighter of deploy and service-level limits counts; none at all is unbounded.
        (lambda c: c[S]["dbg-a"].pop("deploy"), "dbg-a: no CPU limit"),
        (lambda c: c[S]["dbg-a"].pop("deploy"), "dbg-a: no memory limit"),
        (
            lambda c: c[S]["dbg-a"]["deploy"]["resources"]["limits"].pop("memory"),
            "dbg-a: no memory limit",
        ),
        # A published port that is not on 127.0.0.1.
        (
            lambda c: c[S]["ollama-a"]["ports"][0].update(host_ip=ANY_ADDRESS),
            "is published on 0.0.0.0, not 127.0.0.1",
        ),
        (
            lambda c: c[S]["ollama-a"]["ports"][0].pop("host_ip"),
            "is published on every address, not 127.0.0.1",
        ),
        (
            lambda c: c[S]["ollama-a"]["ports"][0].update(host_ip="::1"),
            "is published on ::1, not 127.0.0.1",
        ),
        # Host networking and privileged.
        (lambda c: c[S]["ollama-a"].update(network_mode="host"), "ollama-a: network_mode: host;"),
        (
            lambda c: c["networks"].update(h={"driver": "host"}),
            "network h: the host driver is host networking",
        ),
        (
            lambda c: c[S]["dbg-a"].update(privileged=True),
            "dbg-a: service key privileged is not on the allowlist",
        ),
        # #28 item 1: host networking by another spelling.
        (
            lambda c: c[S]["dbg-a"].update(network_mode="container:some-host-net-container"),
            "dbg-a: network_mode: container:some-host-net-container; only service:",
        ),
        (
            lambda c: c[S]["dbg-a"].update(network_mode="service:elsewhere"),
            "dbg-a: network_mode: service:elsewhere; only service:",
        ),
        # #284 F5: `compose start` of the other services would start node-a by its own lookup.
        (
            lambda c: c[S]["dbg-a"].update(network_mode="service:node-a"),
            "dbg-a: depends on node-a, which `up` starts last",
        ),
        (
            lambda c: c[S]["dbg-a"].update(depends_on=["node-a"]),
            "dbg-a: depends on node-a, which `up` starts last",
        ),
        (
            lambda c: c[S]["cap-a"].update(depends_on={"node-a": {"condition": "service_started"}}),
            "cap-a: depends on node-a, which `up` starts last",
        ),
        # #284 F15: node-a starts outside Compose's wait, which would wait for a one-shot it
        # depends on to stay running.
        (
            lambda c: c[S]["node-a"].update(
                depends_on={
                    "ollama-a": {"condition": "service_started"},
                    "dbg-a": {"condition": "service_completed_successfully"},
                }
            ),
            "node-a: waits for dbg-a to be service_completed_successfully;",
        ),
        # #284 F16: `start --wait` accepts a running service with no health check, which
        # Compose's own start refuses for a required service_healthy dependency.
        (
            lambda c: c[S]["node-a"].update(
                depends_on={"dbg-a": {"condition": "service_healthy", "required": True}}
            ),
            "node-a: waits for dbg-a to be service_healthy;",
        ),
        (
            lambda c: c[S]["dbg-a"].update(network_mode="service:dbg-a"),
            "dbg-a: network_mode: service:dbg-a; only service:",
        ),
        (lambda c: c[S]["dbg-a"].update(network_mode="none"), "dbg-a: network_mode: none;"),
        (
            lambda c: c["networks"].update(x={"external": True, "name": "host"}),
            "network x: external networks are refused",
        ),
        # #28 item 2: inherited mounts and external volumes.
        (
            lambda c: c[S]["dbg-a"].update(volumes_from=["some-container"]),
            "dbg-a: service key volumes_from is not on the allowlist",
        ),
        (
            lambda c: c["volumes"].update(cache={"external": True, "name": "cache"}),
            "volume cache: external volumes are refused",
        ),
        # #28 item 3: replicas and scale multiply the limits.
        (  # 3 + 2 x 0.5 + 0.25
            lambda c: c[S]["cap-a"]["deploy"].update(replicas=2),
            "the CPU limits sum to 4.25, above 4",
        ),
        (
            lambda c: c[S]["cap-a"].update(scale=3),
            "the memory limits sum to 6.62 GiB, above 6 GiB",
        ),
        # #28 item 4: host-sharing keys, refused because they are not on the allowlist.
        *[
            (
                lambda c, k=key, v=value: c[S]["dbg-a"].update({k: v}),
                f"dbg-a: service key {key} is not on the allowlist",
            )
            for key, value in [
                ("pid", "host"),
                ("ipc", "host"),
                ("userns_mode", "host"),
                ("devices", [{"source": "/dev/kmsg", "target": "/dev/kmsg"}]),
                ("security_opt", ["seccomp=unconfined"]),
                ("security_opt", ["apparmor=unconfined"]),
                ("cgroup_parent", "/"),
                ("sysctls", {"net.ipv4.ip_forward": "1"}),
                ("build", {"context": ".", "network": "host"}),
            ]
        ],
        (
            lambda c: c[S]["dbg-a"]["deploy"]["resources"].update(
                reservations={"devices": [{"capabilities": ["gpu"]}]}
            ),
            "dbg-a: deploy.resources key reservations is not on the allowlist",
        ),
        (
            lambda c: c[S]["dbg-a"]["deploy"].update(mode="global"),
            "dbg-a: deploy key mode is not on the allowlist",
        ),
        (
            lambda c: c[S]["dbg-a"]["deploy"]["resources"]["limits"].update(pids=10),
            "dbg-a: deploy.resources.limits key pids is not on the allowlist",
        ),
        # Capabilities: only NET_RAW/NET_ADMIN, only on capture containers, which drop the rest.
        (
            lambda c: c[S]["cap-a"]["cap_add"].append("SYS_ADMIN"),
            "cap-a: capabilities ['SYS_ADMIN'] beyond NET_RAW/NET_ADMIN",
        ),
        (
            lambda c: c[S]["cap-a"].update(cap_add=["ALL"]),
            "cap-a: capabilities ['ALL'] beyond NET_RAW/NET_ADMIN",
        ),
        (
            lambda c: c[S]["cap-a"].pop("cap_drop"),
            "cap-a: a capture container must drop all other capabilities",
        ),
        (
            lambda c: c[S]["dbg-a"].update(cap_add=["CAP_NET_RAW"]),
            "dbg-a: added capabilities ['NET_RAW']; only capture containers",
        ),
        # A Docker socket mount, or a bind mount outside ppe/.
        (
            lambda c: c[S]["dbg-a"].update(
                volumes=[{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}]
            ),
            "dbg-a: mounts the Docker socket (/var/run/docker.sock)",
        ),
        (
            lambda c: c[S]["dbg-a"].update(
                volumes=[{"type": "volume", "source": "x", "target": "/run/docker.sock"}]
            ),
            "dbg-a: mounts the Docker socket (x)",
        ),
        (
            lambda c: c[S]["dbg-a"].update(volumes=["/etc:/host-etc"]),
            "dbg-a: bind mount /etc:/host-etc is outside ppe/",
        ),
        (
            lambda c: c["volumes"].update(
                v={"driver_opts": {"type": "none", "o": "bind", "device": "/etc"}}
            ),
            "volume v: bind device /etc is outside ppe/data/",
        ),
        # #250 F33: node-a's state volume uses Docker's own storage.
        (
            lambda c: c["volumes"].update(
                {"state-a": {"driver_opts": {"type": "none", "o": "bind", "device": "/x"}}}
            ),
            "volume state-a: driver_opts {'type': 'none', 'o': 'bind', 'device': '/x'}; "
            "node-a's state volume must use Docker's own storage",
        ),
        # The rest are allowlists too: volume drivers and options, network drivers, mounts.
        (
            lambda c: c["volumes"].update(v={"driver": "some-plugin"}),
            "volume v: driver some-plugin; only local is allowed",
        ),
        (
            lambda c: c["volumes"].update(
                v={"driver_opts": {"type": "nfs", "o": "addr=192.0.2.1", "device": ":/x"}}
            ),
            "volume v: driver_opts {'type': 'nfs'",
        ),
        (
            lambda c: c["networks"].update(m={"driver": "macvlan"}),
            "network m: driver macvlan; only bridge is allowed",
        ),
        (
            lambda c: c["networks"]["default"].update(driver_opts={"parent": "eth0"}),
            "network default: driver_opts are refused",
        ),
        (
            lambda c: c[S]["dbg-a"].update(
                volumes=[{"type": "npipe", "source": "x", "target": "/p"}]
            ),
            "dbg-a: mount type npipe is not on the allowlist",
        ),
        (lambda c: c.update(configs={"k": {"file": "/etc/passwd"}}), "config k: file /etc/passwd"),
        (lambda c: c.update(secrets={"k": {"file": "/root/.ssh/id"}}), "secret k: file /root"),
        (lambda c: c.update(services={}), "the configuration has no services"),
        # #250 F27-A: an explicit name outside the project's namespace.
        (
            lambda c: c["volumes"].update(cache={"name": "other_data"}),
            "volume cache: its name other_data is outside the project's own (seriatim-ppe_cache)",
        ),
        (
            lambda c: c["networks"].update(default={"name": "bridge"}),
            "network default: its name bridge is outside the project's own",
        ),
    ],
)
def test_each_rule_refuses(good, ppe, edit, message):
    problems = refused(change(good, edit), ppe)
    assert any(message in p for p in problems), problems


def test_bind_mounts_resolve_symlinks_and_dot_dots(good, ppe, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = ppe / "data" / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges on this platform")
    for source in (str(link), str(ppe / "data" / ".." / ".." / "outside")):
        config = change(
            good,
            lambda c, s=source: c[S]["dbg-a"].update(
                volumes=[{"type": "bind", "source": s, "target": "/x"}]
            ),
        )
        assert any("is outside ppe/" in p for p in refused(config, ppe))


def test_replicas_and_scale_within_the_ceiling_pass(good, ppe):
    """One replica is the default; scale or replicas of 1, or 0, change nothing."""
    for edit in (
        lambda c: c[S]["dbg-a"]["deploy"].update(replicas=1),
        lambda c: c[S]["dbg-a"].update(scale=1),
        lambda c: c[S]["cap-a"].update(scale=0),
    ):
        assert refused(change(good, edit), ppe) == []


def test_the_larger_of_scale_and_replicas_counts(good, ppe):
    config = change(good, lambda c: c[S]["cap-a"].update(scale=1))
    config[S]["cap-a"]["deploy"]["replicas"] = 2
    assert any("the CPU limits sum to 4.25" in p for p in refused(config, ppe))


def test_resolve_binds_writes_real_paths(good, ppe, tmp_path):
    """#28 item 5: bind sources are resolved once, so Docker gets the path the guard checked."""
    real = ppe / "data" / "real"
    real.mkdir()
    link = ppe / "data" / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges on this platform")
    config = change(
        good,
        lambda c: c[S]["dbg-a"].update(
            volumes=[
                {"type": "bind", "source": str(link), "target": "/x"},
                {"type": "volume", "source": "cache", "target": "/c"},
            ]
        ),
    )
    # A device of its own, not a service's bind source (#250 F27), through a link too.
    (ppe / "data" / "real-v").mkdir()
    (ppe / "data" / "link-v").symlink_to(ppe / "data" / "real-v", target_is_directory=True)
    opts = {"type": "none", "o": "bind", "device": str(ppe / "data" / "link-v")}
    config["volumes"]["v"] = {"driver_opts": opts}
    config["configs"] = {"k": {"file": str(link / "f")}, "e": {"environment": "E"}}
    resolved = g.resolve_binds(config)
    assert resolved[S]["dbg-a"]["volumes"][0]["source"] == os.path.realpath(real)
    assert resolved[S]["dbg-a"]["volumes"][1]["source"] == "cache"
    device = resolved["volumes"]["v"]["driver_opts"]["device"]
    assert device == os.path.realpath(ppe / "data" / "real-v")
    assert resolved["configs"]["k"]["file"] == os.path.realpath(real / "f")
    assert config[S]["dbg-a"]["volumes"][0]["source"] == str(link)  # a copy, not in place
    assert refused(resolved, ppe) == []


def test_a_resolved_path_with_a_dollar_is_refused(good, ppe):
    """Compose interpolates the effective file again at `up`: ${X:-..} would become `..`."""
    target = ppe / "data" / "${X:-..}"
    link = ppe / "data" / "link"
    try:
        target.mkdir()
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this platform can't name a directory ${X:-..}, or make a symlink")
    config = change(
        good,
        lambda c: c[S]["dbg-a"].update(
            volumes=[{"type": "bind", "source": str(link), "target": "/x"}]
        ),
    )
    config["volumes"]["v"] = {"driver_opts": {"type": "none", "o": "bind", "device": str(link)}}
    config["secrets"] = {"k": {"file": str(link)}}
    problems = refused(g.resolve_binds(config), ppe)
    for what in ("dbg-a: bind mount", "volume v: bind device", "secret k: file"):
        assert any(p.startswith(what) and "contains '$'" in p for p in problems), problems


def test_a_mount_of_ppe_itself_is_inside(good, ppe):
    config = change(
        good,
        lambda c: c[S]["dbg-a"].update(
            volumes=[{"type": "bind", "source": str(ppe), "target": "/x"}]
        ),
    )
    assert refused(config, ppe) == []


# --- where it may run -------------------------------------------------------------------


def test_ci_needs_github_actions(tmp_path):
    g.check_where(True, {"GITHUB_ACTIONS": "true"}, "runner", tmp_path / ".allowed-host")
    for env in ({}, {"GITHUB_ACTIONS": "false"}, {"GITHUB_ACTIONS": "1"}):
        with pytest.raises(g.GuardError, match="--ci is accepted only when GITHUB_ACTIONS=true"):
            g.check_where(True, env, "runner", tmp_path / ".allowed-host")


def test_a_local_run_needs_the_allowed_host(tmp_path):
    allowed = tmp_path / ".allowed-host"
    with pytest.raises(g.GuardError, match="local runs need .allowed-host"):
        g.check_where(False, {"GITHUB_ACTIONS": "true"}, "dev-box", allowed)
    allowed.write_text("dev-box\n")
    g.check_where(False, {}, "dev-box", allowed)
    for host in ("other", "dev-box2", ""):
        with pytest.raises(g.GuardError, match="is not the one .allowed-host names"):
            g.check_where(False, {}, host, allowed)
    allowed.write_text("\n")
    with pytest.raises(g.GuardError, match="is not the one"):
        g.check_where(False, {}, "", allowed)


@pytest.mark.parametrize(
    ("env", "context", "ok"),
    [
        ({}, "unix:///var/run/docker.sock", True),
        ({}, "unix:///run/user/1000/docker.sock", True),
        ({"DOCKER_HOST": "unix:///var/run/docker.sock"}, "tcp://192.0.2.1:2376", True),
        ({}, "tcp://192.0.2.1:2376", False),
        ({}, "ssh://user@example.invalid", False),
        ({"DOCKER_HOST": "tcp://192.0.2.1:2375"}, "unix:///var/run/docker.sock", False),
        ({"DOCKER_HOST": "ssh://example.invalid"}, "unix:///var/run/docker.sock", False),
    ],
)
def test_only_a_local_socket_endpoint(env, context, ok):
    if ok:
        g.check_endpoint(env, context)
    else:
        with pytest.raises(g.GuardError, match="is not the local socket"):
            g.check_endpoint(env, context)


# --- up, down, purge, without Docker ------------------------------------------------------


class FakeDocker:
    """Records every command; answers `context inspect` and `compose config`.

    At `compose up` it records the file it was given: its path, mode and contents.
    """

    def __init__(self, config: dict, context: str = "unix:///var/run/docker.sock"):
        self.config, self.context, self.calls = config, context, []
        self.started: dict = {}
        self.volumes: set[str] = set()
        self.fail_init = False  # #250 F2
        self.written = False  # the state volume holds a state file
        self.recorded = False  # #250 F12, F13
        self.labelled = False  # #250 F14
        self.generation = 0  # state volumes made
        self.malformed = False  # #250 F16
        self.during_first_init = None
        self.after_create = None  # #250 F17
        self.after_inspect = None  # called once its labels are read (#250 F18)
        # Called in `compose up` after Compose's external-volume check, before Docker mounts
        # the volume in node-a's new container; a volume missing then is made, unlabelled.
        self.at_mount = None
        self.bare = False  # #250 F17
        self.nonce = "0" * 16  # its FIRST_INIT_LABEL value, when labelled
        self.marks: set[str] = set()  # PENDING_MARK volumes (#250 F30)
        self.lookalikes: list[str] = []  # #250 F34
        self.options: dict[str, dict] = {}  # #250 F21
        self.drivers: dict[str, str] = {}  # #285; "local" if absent
        self.record_answer: str | None = None
        # "up", "check", "init-state", "record" or "restart": killed there
        self.interrupt_at: str | None = None
        self.fail_at: str | None = None
        self.foreign: dict[str, str] = {}  # name: owner
        self.in_use = False
        self.running = False  # node-a's sidecar has been started
        self.helpers: list[str] = []  # the states of first-init containers left over
        self.helper_label = g.PROJECT  # their RUN_LABEL
        self.env_input: str | None = None  # the first-init run's standard input (#284 F13)
        self.env: dict = {}  # the environment it gives init-state (#284 F7)
        self.started_answers: list[str] = []  # node-a's state after its start (#284 F9)
        self.start_wait = True  # Compose's `start` has `--wait` (v2.40.3's has not: #284 F17)
        self.compose_version = "2.40.3\n"  # None: `docker compose version` fails

    def __call__(
        self, *cmd: str, capture: bool = False, until: float | None = None, input=None
    ) -> str:
        self.calls.append(cmd)
        # Only the first-init run gets an input: node-a's environment (#284 F13).
        assert (input is not None) == (cmd[:2] == ("docker", "run"))
        if cmd[:3] == ("docker", "context", "inspect"):
            return self.context + "\n"
        if cmd == ("docker", "compose", "start", "--help"):
            wait = "      --wait                   Wait for services to be running|healthy.\n"
            return (
                "Usage:  docker compose start [SERVICE...]\n\nOptions:\n"
                + (wait if self.start_wait else "")
                + "      --wait-timeout int       Maximum duration in seconds to wait\n"
                + "      --dry-run                Execute command in dry run mode\n"
            )
        if cmd == ("docker", "compose", "version", "--short"):
            if self.compose_version is None:
                raise g.GuardError("docker compose version --short ... exited 1")
            return self.compose_version
        if cmd[:2] == ("docker", "info"):
            return DAEMON + "\n"
        if cmd[:3] == ("docker", "volume", "rm"):
            if cmd[-1] in self.marks:
                self.marks.discard(cmd[-1])
            elif cmd[-1] in self.volumes:
                self.volumes.discard(cmd[-1])
                if cmd[-1] == g.STATE_NAME:
                    self.written = self.recorded = self.labelled = self.bare = False
            elif "--force" not in cmd:
                raise g.GuardError(f"docker volume rm {cmd[-1]} exited 1: no such volume")
            return ""
        if cmd[:3] == ("docker", "volume", "create") and g.PENDING_MARK in cmd[-1]:
            nonce = cmd[-1].removeprefix(g.PENDING_MARK)
            assert cmd[-1] not in self.marks and f"{g.OWNER_LABEL}={g.PROJECT}" in cmd
            assert (
                f"{g.PENDING_LABEL}={nonce}" in cmd and f"{g.PROJECT}_state-a" not in self.volumes
            )
            self.marks.add(cmd[-1])
            return cmd[-1] + "\n"
        if cmd[:3] == ("docker", "volume", "ls") and "--filter" in cmd:
            assert cmd[-1] == f"label={g.PENDING_LABEL}" and g.PENDING_LABEL in cmd[4]
            mine = [
                f"{m}\t{m.removeprefix(g.PENDING_MARK)}\t{g.PROJECT}" for m in sorted(self.marks)
            ]
            return "".join(f"{line}\n" for line in mine + self.lookalikes)
        if cmd[:3] == ("docker", "volume", "create"):
            assert cmd[-1] == f"{g.PROJECT}_{g.STATE_VOLUME}" and cmd[-1] not in self.volumes
            assert "--opt" not in cmd  # it uses Docker's own storage (#250 F33)
            self.volumes.add(cmd[-1])
            self.generation += 1
            label = [a for a in cmd if a.startswith(f"{g.FIRST_INIT_LABEL}=")]
            self.labelled, self.bare = bool(label), False
            if label:
                self.nonce = label[0].partition("=")[2]
            hook, self.after_create = self.after_create, None
            if hook:
                hook()
            return cmd[-1] + "\n"
        if cmd[:3] == ("docker", "volume", "inspect") and ".Driver" in cmd[4]:
            assert cmd[-1] in self.volumes
            return self.drivers.get(cmd[-1], "local") + "\n"
        if cmd[:3] == ("docker", "volume", "inspect") and ".Options" in cmd[4]:
            assert cmd[-1] in self.volumes
            return json.dumps(self.options.get(cmd[-1])) + "\n"
        if cmd[:3] == ("docker", "volume", "inspect"):
            owner = self.foreign.get(f"volume {cmd[-1]}")
            if owner is not None:  # another's: some label, but not this project's
                return (
                    json.dumps({"org.example.app": "x"} | ({g.OWNER_LABEL: owner} if owner else {}))
                    + "\n"
                )
            assert cmd[-1] in self.volumes
            if self.bare:
                return "null\n"  # what Docker prints for a volume with no labels
            labels = {g.OWNER_LABEL: g.PROJECT}
            if self.labelled:
                labels[g.FIRST_INIT_LABEL] = self.nonce
            hook, self.after_inspect = self.after_inspect, None
            if hook:
                hook()
            return json.dumps(labels) + "\n"
        if cmd[:4] == ("docker", "inspect", "--format", g.STARTED_FORMAT):  # #284 F9
            assert cmd[4] == f"node-a-{self.generation}" and self.running
            return self.started_answers.pop(0) if self.started_answers else "running\t\n"
        if cmd[:2] == ("docker", "inspect"):  # node-a's container, for the first-init run
            assert cmd[2:4] == ("--format", g.INSPECT_FORMAT)
            return f"{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t" + json.dumps(NODE_ENV) + "\n"
        if cmd[:3] == ("docker", "ps", "--all"):  # a first-init container left over (#284 F3)
            fmt = "{{.ID}}\t{{.State}}\t{{json (.Label " + f'"{g.RUN_LABEL}"' + ")}}"
            assert cmd[3:] == (
                "--no-trunc",
                "--filter",
                f"name=^/?{g.FIRST_INIT_NAME}$",
                "--format",
                fmt,
            )
            label = json.dumps(self.helper_label)  # Docker's json: the whole value (#284 F11)
            return "".join(f"{HELPER_ID}\t{s}\t{label}\n" for s in self.helpers)
        if cmd[:2] == ("docker", "rm") and cmd[2:3] != ("--force",):
            # By the id checked, never by the name (#284 F6).
            assert cmd == ("docker", "rm", HELPER_ID) and self.helpers
            if self.helpers[0] in g.LIVE_STATES:  # it started meanwhile: plain rm refuses
                raise g.GuardError("docker rm seriatim-ppe-first-init exited 1: it is running")
            self.helpers = []
            return ""
        if cmd[:2] == ("docker", "run"):
            # Docker removes no volume a container uses: node-a's container is the volume's
            # generation's, and a run with the mounts of one that went with its volume fails.
            assert cmd[-1 - len(g.FIRST_INIT) : -1] == g.FIRST_INIT
            assert not self.helpers  # the name is free (#284 F3)
            # On standard input, never in an env file or the run's own environment (#284 F13).
            assert "-i" in cmd and not {"--env-file", "--env", "-e"} & set(cmd)
            self.env_input = input
            self.env = json.loads(input)
            container = cmd[cmd.index("--volumes-from") + 1]
            if container != f"node-a-{self.generation}":
                raise g.GuardError(f"docker run ... exited 125: No such container: {container}")
        if cmd[:2] == ("docker", "volume") or cmd[:2] == ("docker", "network"):
            assert cmd[2:4] == ("ls", "--format") and g.OWNER_LABEL in cmd[4]
            mine = sorted(self.volumes) if cmd[1] == "volume" else [f"{g.PROJECT}_default"]
            theirs = [
                (n.partition(" ")[2], o) for n, o in self.foreign.items() if n.startswith(cmd[1])
            ]
            owner = "" if self.bare and cmd[1] == "volume" else g.PROJECT
            marks = [(m, g.PROJECT) for m in sorted(self.marks)] if cmd[1] == "volume" else []
            return "".join(f"{n}\t{o}\n" for n, o in [(v, owner) for v in mine] + marks + theirs)
        if cmd[:2] == ("docker", "run"):
            assert not self.running  # node-a's sidecar has not started (#284)
            generation = self.generation
            hook, self.during_first_init = self.during_first_init, None
            if hook:
                hook()
            if self.generation != generation:
                raise g.GuardError("docker compose -p seriatim-ppe ... exited 137")
            if self.interrupt_at == "check":
                raise KeyboardInterrupt
            if self.record_answer is not None:
                return self.record_answer
            if self.malformed:
                raise g.GuardError("docker compose ... exited 1: ... is not a regular file")
            if self.recorded:
                return "kept\n"
            if cmd[-1] != "new" and not self.written:
                raise g.GuardError("docker compose ... exited 1: ... it stays offline ...")
            if self.interrupt_at == "init-state":
                raise KeyboardInterrupt
            self.calls.append(("init-state",))
            already, self.written = self.written, True
            if self.fail_init:  # e.g. the directory fsync failed after the rename
                raise g.GuardError("docker compose -p seriatim-ppe ... exited 1")
            if self.interrupt_at == "record":
                raise KeyboardInterrupt
            self.recorded = True
            if already:
                out = "seriatim-node: init-state: already initialised, left unchanged: ...\n"
            else:
                out = "seriatim-node: init-state: created /var/lib/seriatim/node-state.json\n"
            return out + "initialised\n"
        if "config" in cmd:
            return json.dumps(self.config)
        if "--volumes" in cmd and not self.in_use:
            # Compose leaves an external volume; `purge` must name state-a as its own.
            down = json.loads(Path(cmd[cmd.index("-f") + 1]).read_text())
            assert not (down.get("volumes") or {}).get(g.STATE_VOLUME, {}).get("external")
            self.volumes.clear()
            self.options.clear()
            self.written = self.recorded = self.labelled = self.bare = False
        if cmd[6:7] == ("ps",):
            assert cmd[7:] == ("--all", "-q", "node-a")
            return f"node-a-{self.generation}\n"
        if cmd[6:7] == ("create",) and f"{g.PROJECT}_{g.STATE_VOLUME}" not in self.volumes:
            f = Path(cmd[cmd.index("-f") + 1])
            if json.loads(f.read_text())["volumes"][g.STATE_VOLUME].get("external"):
                raise g.GuardError("docker compose ... exited 1: external volume not found")
            self.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
            self.generation += 1
        if cmd[6:7] == ("create",):
            self.running = False
            f = Path(cmd[cmd.index("-f") + 1])
            for key, vol in json.loads(f.read_text())["volumes"].items():
                if (vol or {}).get("driver_opts"):
                    self.volumes.add(f"{g.PROJECT}_{key}")
                    self.options[f"{g.PROJECT}_{key}"] = vol["driver_opts"]
            hook, self.at_mount = self.at_mount, None
            if hook:
                hook()
            if f"{g.PROJECT}_{g.STATE_VOLUME}" not in self.volumes:
                # Docker makes a missing named volume when it creates the container that
                # mounts it, with no labels at all.
                self.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
                self.generation += 1
                self.bare, self.labelled = True, False
        if cmd[6:7] in (("create",), ("start",)):
            # "up" is the create, the first Compose step; "restart" the start after the record.
            where = "up" if cmd[6] == "create" else "restart"
            if self.interrupt_at == where:
                raise KeyboardInterrupt
            if self.fail_at == where:
                raise g.GuardError("docker compose -p seriatim-ppe ... exited 1")
            f = Path(cmd[cmd.index("-f") + 1])
            self.started = {
                "path": f,
                "mode": f.stat().st_mode & 0o777,
                "dir_mode": f.parent.stat().st_mode & 0o777,
                "config": json.loads(f.read_text()),
            }
            if where == "restart":  # every service but node-a, which starts by its id (#284 F5)
                assert "node-a" not in cmd[7:] and cmd[7] == "--wait" and len(cmd) > 8
        if cmd[:2] == ("docker", "start"):
            # After ollama-a, whose network namespace node-a's is.
            others = set(self.config["services"]) - {"node-a"}
            assert len(cmd) == 3 and (not others or any(c[6:7] == ("start",) for c in self.calls))
            if cmd[2] != f"node-a-{self.generation}":
                raise g.GuardError(f"docker start {cmd[2]} exited 1: No such container")
            self.running = True
        return ""

    def compose_verbs(self) -> list[str]:
        return [c[6] for c in self.calls if c[:3] == ("docker", "compose", "-p")]


@pytest.fixture
def isolated(monkeypatch, ppe):
    monkeypatch.setattr(g, "PPE_DIR", ppe)
    monkeypatch.setattr(g, "DATA_DIR", ppe / "data")
    monkeypatch.setattr(g, "ALLOWED_HOST", ppe / ".allowed-host")
    monkeypatch.setattr(g.tempfile, "tempdir", str(ppe.parent))
    monkeypatch.setattr(g, "wait_for_ollama", lambda: "0.40.16")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("DOCKER_HOST", "")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    (ppe / "node.toml").write_text(NODE_TOML, encoding="utf-8")
    monkeypatch.setattr(g, "_take_lock", FakeLock().take)
    monkeypatch.setattr(g, "lock_image", lambda: PIN)
    return ppe


IMAGE_ID = "sha256:" + "ab" * 32  # node-a's image, as `docker inspect` names it
NODE_ENV = ["PYTHONPATH=/opt/seriatim", "SERIATIM_NODE_ID=node-a"]
HELPER_ID = "f1" * 32  # a first-init container left over, as `docker ps` names it
NANO_CPUS, MEMORY = 500_000_000, 384 * 1024**2  # node-a's limits in ppe/compose.yaml
DAEMON = "fake-daemon-id"  # what FakeDocker's `docker info` reports
NODE_TOML = '# limits\n\n[[num_ctx_limits]]\npattern = "qwen2.5:0.5b"\nmax = 32768\n'
KEY_RE = re.compile(r"^seriatim_[A-Za-z0-9_-]{43}$")  # seriatim-node keygen's format


def written_keys(data: Path) -> tuple[dict, dict]:
    """keys.json, and the node.toml `up` wrote beside it, parsed."""
    keys = json.loads((data / "keys.json").read_text(encoding="utf-8"))
    config = tomllib.loads((data / "config" / "node.toml").read_text(encoding="utf-8"))
    return keys, config


def test_up_checks_then_starts_from_the_checked_configuration(isolated, good, monkeypatch):
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    # A first up: `up` makes the state volume, labelled, and the containers, none started; it
    # has no record, so one run with node-a's mounts runs init-state and writes the record
    # before any sidecar starts (#284). The run takes its mounts from the container `compose
    # ps` named before the label was read (#250 F18).
    first = ["config", "create", "ps", "start"]
    assert docker.compose_verbs() == first + ["exec"] * len(g.MODELS)
    made = next(c for c in docker.calls if c[:3] == ("docker", "volume", "create"))
    create = next(c for c in docker.calls if c[6:7] == ("create",))
    assert docker.calls.index(made) < docker.calls.index(create)
    ps = next(c for c in docker.calls if c[6:7] == ("ps",))
    inspect = next(c for c in docker.calls if c[:3] == ("docker", "volume", "inspect"))
    first_init = next(c for c in docker.calls if c[:2] == ("docker", "run"))
    up = next(c for c in docker.calls if c[6:7] == ("start",))
    order = [docker.calls.index(c) for c in (create, ps, inspect, first_init, up)]
    assert order == sorted(order)
    # node-a's CPU and memory limits bound it (#284 F1); its environment comes on standard
    # input, never in the arguments (#284 F4, F13), as one JSON object (#284 F7).
    assert first_init == (
        "docker", "run", "--rm", "-i", "--name", "seriatim-ppe-first-init",
        "--label", f"{g.RUN_LABEL}={g.PROJECT}", "--entrypoint", "",
        "--network", "none", "--cap-drop", "ALL", "--cpus", "0.5", "--memory", str(MEMORY),
        "--volumes-from", "node-a-1", IMAGE_ID, *g.FIRST_INIT, "new",
    )  # fmt: skip
    assert docker.env == dict(e.split("=", 1) for e in NODE_ENV)
    assert not set(NODE_ENV) & set(first_init)
    assert docker.recorded and docker.written and docker.labelled
    # node-a reads the new keys; an older PPE's fwd-a is removed; the created containers start.
    assert create[7:] == ("--force-recreate", "--remove-orphans")
    # `compose start` makes no container; node-a's starts by the id checked (#284 F5).
    services = sorted(set(good["services"]) - {"node-a"})
    assert up[7:] == ("--wait", *services)
    assert docker.calls[docker.calls.index(up) + 1] == ("docker", "start", "node-a-1")
    started = docker.started
    # The checked configuration, but for node-a's state volume, which is external to Compose,
    # so it makes no unlabelled one (#250 F17). Built here, not with starting_config (F22).
    state = {"external": True, "name": f"{g.PROJECT}_{g.STATE_VOLUME}"}
    expected = g.resolve_binds(good)
    expected["volumes"][g.STATE_VOLUME] = state
    assert started["config"] == expected
    for c in docker.calls[-len(g.MODELS) :]:
        assert c[c.index("-f") + 1] == str(started["path"])
    pulled = [c[-1] for c in docker.calls if "pull" in c]
    assert pulled == ["qwen2.5:0.5b", "qwen2.5:1.5b", "all-minilm:22m"]
    assert (isolated / "data" / "capture").is_dir()
    if os.name != "nt":  # node-a, root with no capability, writes it
        metrics = isolated / "data" / "metrics"
        assert (metrics / "textfile").stat().st_mode & 0o777 == 0o777
        assert metrics.stat().st_mode & 0o777 == 0o700  # no other account gets that far
    assert not started["path"].parent.exists()  # the private directory is removed afterwards


def test_no_sidecar_runs_while_a_first_init_is_finished(isolated, good, monkeypatch):
    """#284: a first initialisation finished on a running PPE (its record lost before it was
    written, the mark still there) runs with node-a's sidecar stopped, so no admin write can
    land between init-state's check and its write; the sidecar starts once the record is
    there."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert docker.running
    docker.recorded = False
    docker.marks.add(g.PENDING_MARK + docker.nonce)
    seen = []
    docker.during_first_init = lambda: seen.append(docker.running)
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert seen == [False]
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.recorded and docker.running and not docker.marks
    run = next(i for i, c in enumerate(docker.calls) if c[:2] == ("docker", "run"))
    up = next(i for i, c in enumerate(docker.calls) if c[6:7] == ("start",))
    assert run < up


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "\n",
        f"{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\tnot json\n",
        f"\t{NANO_CPUS}\t{MEMORY}\t[]\n",
        f"{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t[1]\n",
        f"{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t{{}}\n",
        f'{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t["PATH"]\n',  # would copy the guard's own PATH
        f"{IMAGE_ID}\t{{}}\n",  # the old answer, with no limits
        # No CPU or no memory limit: the run would be unbounded (#284 F1).
        f"{IMAGE_ID}\t0\t{MEMORY}\t[]\n",
        f"{IMAGE_ID}\t{NANO_CPUS}\t0\t[]\n",
        f"{IMAGE_ID}\t-1\t{MEMORY}\t[]\n",
        # Entries no environment can hold (#284 F4, F7).
        f'{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t["=x"]\n',
        f'{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t["A=x\\u0000y"]\n',
    ],
)
def test_an_unreadable_node_a_container_stops_up(isolated, good, monkeypatch, capsys, answer):
    """#284: the first-init run takes node-a's image and environment from its container; an
    answer without both stops `up` before anything runs in the volume or starts."""
    docker = FakeDocker(good)
    real = docker.__call__

    def inspecting(*cmd, capture=False):
        if cmd[:2] == ("docker", "inspect"):
            docker.calls.append(cmd)
            return answer
        return real(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", inspecting)
    assert g.main(["up", "--ci"]) == 1
    assert "node-a's container node-a-1 was inspected as" in capsys.readouterr().err
    assert not any(c[:2] == ("docker", "run") for c in docker.calls)
    assert docker.compose_verbs() == ["config", "create", "ps"]
    assert not docker.recorded and not docker.written


def test_a_malformed_inspect_answer_never_shows_the_environment(
    isolated, good, monkeypatch, capsys
):
    """#284 F4: node-a's environment may hold a secret, so a malformed answer is not echoed."""
    docker = FakeDocker(good)
    real = docker.__call__
    secret = "SERIATIM_TOKEN=dummy-secret-value"

    def inspecting(*cmd, capture=False):
        if cmd[:2] == ("docker", "inspect"):
            return f"{IMAGE_ID}\t0\t{MEMORY}\t" + json.dumps([secret]) + "\n"
        return real(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", inspecting)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert "was inspected as something other than" in err and "dummy-secret-value" not in err


def test_the_environment_stays_out_of_the_first_init_arguments(isolated, good, monkeypatch):
    """#284 F4: a value from node-a's environment reaches the run on its standard input,
    never in its arguments; F7: any value Compose allows, a line break in it too, reaches it
    as it is."""
    docker = FakeDocker(good)
    real = docker.__call__
    env = [*NODE_ENV, "SERIATIM_TOKEN=dummy-secret-value", "EMPTY=", "SPACED=  a b = c"]
    env += ["MULTI=line one\nline two\r\n", "MY NAME=x", "#HASH=y", "UNI=\u00e9"]

    def inspecting(*cmd, capture=False, until=None, input=None):
        if cmd[:4] == ("docker", "inspect", "--format", g.INSPECT_FORMAT):
            return f"{IMAGE_ID}\t1500000000\t{MEMORY}\t" + json.dumps(env) + "\n"
        return real(*cmd, capture=capture, until=until, input=input)

    monkeypatch.setattr(g, "run", inspecting)
    assert g.main(["up", "--ci"]) == 0
    run = next(c for c in docker.calls if c[:2] == ("docker", "run"))
    assert not any("dummy-secret-value" in a for a in run) and "--env" not in run
    assert docker.env == dict(e.split("=", 1) for e in env)
    assert run[run.index("--cpus") + 1] == "1.5"


def test_a_large_environment_reaches_the_run_whole(isolated, good, monkeypatch):
    """#284 F10, F13: an environment far past Docker's 64 KiB env-file line, here 20 UTF-8
    values of 60,000 bytes (about 3.6 MB as ASCII JSON), goes to the run on its standard
    input, in no environment variable, and arrives whole; `up` goes on."""
    docker = FakeDocker(good)
    real = docker.__call__
    env = [*NODE_ENV, *(f"BIG{i}=" + "\u00e9" * 30_000 for i in range(20))]

    def inspecting(*cmd, capture=False, until=None, input=None):
        if cmd[:4] == ("docker", "inspect", "--format", g.INSPECT_FORMAT):
            return f"{IMAGE_ID}\t{NANO_CPUS}\t{MEMORY}\t" + json.dumps(env) + "\n"
        return real(*cmd, capture=capture, until=until, input=input)

    monkeypatch.setattr(g, "run", inspecting)
    assert g.main(["up", "--ci"]) == 0
    assert len(docker.env_input) > 2 * 1024**2  # past Linux's 2 MiB for an environment
    assert docker.env == dict(e.split("=", 1) for e in env) and docker.running


@pytest.mark.parametrize(
    ("answers", "error"),
    [
        (["exited\t\n"], "is exited, not ready"),
        (["dead\t\n"], "is dead, not ready"),
        (["running\tunhealthy\n"], "is running unhealthy, not ready"),
        (["running\tstarting\n", "running\tunhealthy\n"], "is running unhealthy, not ready"),
        (["restarting\t\n", "exited\t\n"], "is exited, not ready"),
        (["\n"], "is unknown, not ready"),
    ],
)
def test_node_a_started_but_not_ready_stops_up(isolated, good, monkeypatch, capsys, answers, error):
    """#284 F9: `docker start` acknowledges node-a, then `up` waits for it, by the id checked,
    to run and, with a health check, to be healthy, as `compose up --wait` did; a sidecar that
    exits or turns unhealthy stops `up` before Ollama or the models."""
    docker = FakeDocker(good)
    docker.started_answers = list(answers)
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    assert g.main(["up", "--ci"]) == 1
    assert f"node-a's container node-a-1 {error}" in capsys.readouterr().err
    assert not docker.started_answers and "exec" not in docker.compose_verbs()


def test_node_a_becoming_healthy_lets_up_go_on(isolated, good, monkeypatch):
    """#284 F9: a health check still starting is waited for, by node-a's checked id."""
    docker = FakeDocker(good)
    docker.started_answers = ["restarting\t\n", "running\tstarting\n", "running\thealthy\n"]
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    assert g.main(["up", "--ci"]) == 0
    waits = [
        c for c in docker.calls if c[:4] == ("docker", "inspect", "--format", g.STARTED_FORMAT)
    ]
    assert waits == [("docker", "inspect", "--format", g.STARTED_FORMAT, "node-a-1")] * 3
    start = docker.calls.index(("docker", "start", "node-a-1"))
    assert start < docker.calls.index(waits[0]) and "exec" in docker.compose_verbs()


def test_node_a_never_ready_times_out(monkeypatch):
    """#284 F9: a health check that stays `starting` past the wait stops `up`."""
    clock = iter(range(0, 1000, 50))
    monkeypatch.setattr(g.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    calls = []

    def inspect(*cmd, capture=False, until=None, input=None):
        calls.append(until)
        return "running\tstarting\n"

    monkeypatch.setattr(g, "run", inspect)
    with pytest.raises(g.GuardError, match=r"was not ready in 120s: running starting"):
        g.wait_started("abc")
    # Each inspect is bounded too, so a stalled daemon cannot hold `up` past the wait.
    # At 50, 100 and 150 s; each bounded at the deadline, 0 + 120, and 30 s for the last one.
    assert calls == [150] * 3


@pytest.mark.parametrize(
    "answer, state", [("running\thealthy\n", "running healthy"), ("running\t\n", "running")]
)
def test_node_a_ready_only_after_the_wait_times_out(monkeypatch, answer, state):
    """#298: the first inspect starts at 0 s and returns ready at 121 s, past the 120 s wait
    (its subprocess deadline is 150 s): the answer is too late and `up` stops, as for one
    never ready. The message says the inspect returned the ready state late, not that the
    container became ready late, which the guard can't know. The clock moves only inside
    the inspect, so the wait must read it after."""
    now = [0]
    monkeypatch.setattr(g.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(g.time, "sleep", lambda s: pytest.fail("no second inspect"))

    def inspect(*cmd, capture=False, until=None, input=None):
        assert until == 150
        now[0] = 121
        return answer

    monkeypatch.setattr(g, "run", inspect)
    late = rf"was not ready in 120s: the inspect returned {state} only after the deadline$"
    with pytest.raises(g.GuardError, match=late):
        g.wait_started("abc")


@pytest.mark.parametrize("at", [100, 120])
def test_node_a_ready_by_the_deadline_is_in_time(monkeypatch, at):
    """#298: a ready answer by the deadline, at it included, is in time (only past it is late)."""
    now = [0]
    monkeypatch.setattr(g.time, "monotonic", lambda: now[0])

    def inspect(*cmd, capture=False, until=None, input=None):
        now[0] = at
        return "running\thealthy\n"

    monkeypatch.setattr(g, "run", inspect)
    g.wait_started("abc")


@pytest.mark.parametrize(
    "answer, state", [("exited\t\n", "exited"), ("running\tunhealthy\n", "running unhealthy")]
)
def test_node_a_stopped_after_the_wait_says_so(monkeypatch, answer, state):
    """#298: past the wait, a stopped or unhealthy container still reports its own state."""
    now = [0]
    monkeypatch.setattr(g.time, "monotonic", lambda: now[0])

    def inspect(*cmd, capture=False, until=None, input=None):
        now[0] = 121
        return answer

    monkeypatch.setattr(g, "run", inspect)
    with pytest.raises(g.GuardError, match=rf"^node-a's container abc is {state}, not ready$"):
        g.wait_started("abc")


@pytest.mark.parametrize("state", ["created", "exited", "dead"])
def test_a_first_init_container_left_unstarted_is_removed(isolated, good, monkeypatch, state):
    """#284 F3: an `up` cut short between Docker's create and start of the first-init run
    leaves a container `--rm` never removes; the next `up` removes it and goes on."""
    docker = FakeDocker(good)
    docker.helpers = [state]
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    rm = docker.calls.index(("docker", "rm", HELPER_ID))  # by its id, not its name (#284 F6)
    first_init = next(i for i, c in enumerate(docker.calls) if c[:2] == ("docker", "run"))
    assert rm < first_init and docker.recorded and docker.running


@pytest.mark.parametrize("state", ["running", "restarting", "paused", "removing"])
def test_a_first_init_still_running_stops_up(isolated, good, monkeypatch, capsys, state):
    """#284 F3: a first-init step still running, from an `up` killed while it ran, is left to
    end; this `up` stops before its own run, with nothing started."""
    docker = FakeDocker(good)
    docker.helpers = [state]
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert "a first-init step is still running" in capsys.readouterr().err
    assert not any(c[:2] in (("docker", "run"), ("docker", "rm")) for c in docker.calls)
    assert docker.compose_verbs() == ["config", "create", "ps"] and not docker.running


def test_a_first_init_that_starts_before_its_removal_stops_up(isolated, good, monkeypatch):
    """#284 F3: plain `docker rm` refuses a first-init container that started after the check,
    so a live step is never removed under it."""
    docker = FakeDocker(good)
    docker.helpers = ["created"]
    real = docker.__call__

    def starting(*cmd, capture=False):
        if cmd[:2] == ("docker", "rm"):
            docker.helpers = ["running"]
        return real(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", starting)
    assert g.main(["up", "--ci"]) == 1
    assert not any(c[:2] == ("docker", "run") for c in docker.calls)
    assert not docker.running


def test_a_first_init_name_not_the_ppe_s_is_never_removed(isolated, good, monkeypatch, capsys):
    """#284: a container named as the first-init step but without its label is not the PPE's,
    so `up` neither removes it nor runs (a name proves nothing; #250 F23)."""
    docker = FakeDocker(good)
    docker.helpers, docker.helper_label = ["exited"], ""
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert "that is not the PPE's first-init step" in capsys.readouterr().err
    assert not any(c[:2] in (("docker", "run"), ("docker", "rm")) for c in docker.calls)


@pytest.mark.parametrize(
    "label",
    [f"{g.PROJECT}\tx", f"{g.PROJECT}\nx", f"{g.PROJECT} ", f"x\t{g.PROJECT}", None],
)
def test_a_first_init_label_like_the_ppe_s_is_never_removed(
    isolated, good, monkeypatch, capsys, label
):
    """#284 F11: the label is compared whole, from Docker's JSON, so a value holding a tab, a
    line break or more after the PPE's is not taken for it; nor is an answer that is not
    JSON."""
    docker = FakeDocker(good)
    docker.helpers = ["exited"]
    real = docker.__call__

    def listing(*cmd, capture=False, input=None):
        if cmd[:3] == ("docker", "ps", "--all"):
            real(*cmd, capture=capture)  # FakeDocker checks the arguments
            raw = json.dumps(label) if label is not None else g.PROJECT
            return f"{HELPER_ID}\texited\t{raw}\n"
        return real(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", listing)
    assert g.main(["up", "--ci"]) == 1
    assert "that is not the PPE's first-init step" in capsys.readouterr().err
    assert not any(c[:2] in (("docker", "run"), ("docker", "rm")) for c in docker.calls)


def test_a_first_init_with_a_short_id_is_never_removed(isolated, good, monkeypatch, capsys):
    """#284 F6: only a full id, which Docker never reads as a name, is removed."""
    docker = FakeDocker(good)
    docker.helpers = ["exited"]
    real = docker.__call__

    def listing(*cmd, capture=False, input=None):
        out = real(*cmd, capture=capture, input=input)
        return out.replace(HELPER_ID, HELPER_ID[:12]) if cmd[:2] == ("docker", "ps") else out

    monkeypatch.setattr(g, "run", listing)
    assert g.main(["up", "--ci"]) == 1
    assert "that is not the PPE's first-init step" in capsys.readouterr().err
    assert not any(c[:2] in (("docker", "run"), ("docker", "rm")) for c in docker.calls)


@pytest.mark.parametrize(("state", "code"), [("created", 0), ("running", 1)])
def test_purge_clears_a_first_init_left_unstarted(isolated, good, monkeypatch, state, code):
    """#284: a first-init container left unstarted holds the state volume, so `purge` removes
    it first; one still running stops the purge with its volume kept."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    docker.helpers = [state]
    assert g.main(["purge", "--ci"]) == code
    assert (g.STATE_NAME in docker.volumes) == bool(code)
    assert (("docker", "rm", HELPER_ID) in docker.calls) != bool(code)


@pytest.mark.parametrize("at", ["after-first-init", "during-start"])
def test_node_a_s_container_replaced_before_its_start_stops_up(
    isolated, good, monkeypatch, capsys, at
):
    """#284 F5: node-a's container starts by the id checked, never by a fresh lookup: if it
    is replaced after the first-init step, or while the other services start (the handoff to
    startup), `up` stops, and the replacement, on a volume nothing checked, never starts."""
    docker = FakeDocker(good)
    real = docker.__call__

    def replacing(*cmd, capture=False, input=None):
        out = real(*cmd, capture=capture, input=input)
        hook = ("docker", "run") if at == "after-first-init" else ("docker", "compose")
        if cmd[: len(hook)] == hook and (at != "during-start" or cmd[6:7] == ("start",)):
            docker.generation += 1  # node-a-1 gone; node-a-2, unchecked, in its place
        return out

    monkeypatch.setattr(g, "run", replacing)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert "node-a's container node-a-1, checked above, did not start" in err
    assert ("docker", "start", "node-a-1") in docker.calls
    assert not any(c[:2] == ("docker", "start") and c[2] != "node-a-1" for c in docker.calls)
    assert docker.compose_verbs() == ["config", "create", "ps", "start"] and not docker.running


def test_node_a_alone_starts_only_by_its_checked_id(isolated, good, monkeypatch, capsys):
    """#284 F5: with no service but node-a, `compose start` would name none and so start the
    whole project by a fresh lookup; `up` runs no `compose start` at all, and node-a starts
    only by the id checked, so a replacement made meanwhile never starts."""
    node_a = {k: v for k, v in good["services"]["node-a"].items() if k != "network_mode"}
    only = {**good, "services": {"node-a": {**node_a, "networks": {"default": None}}}}
    assert not g.refusals(g.resolve_binds(only))  # the overseer's case: it passes the guard
    docker = FakeDocker(only)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert docker.compose_verbs() == ["config", "create", "ps"] + ["exec"] * len(g.MODELS)
    assert ("docker", "start", "node-a-1") in docker.calls and docker.running
    docker.calls.clear()
    real = docker.__call__

    def replacing(*cmd, capture=False, input=None):
        out = real(*cmd, capture=capture, input=input)
        if cmd[:2] == ("docker", "run"):
            docker.generation += 1  # node-a-2, unchecked, in node-a-1's place
        return out

    monkeypatch.setattr(g, "run", replacing)
    assert g.main(["up", "--ci"]) == 1
    assert "node-a's container node-a-1, checked above, did not start" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config", "create", "ps"] and not docker.running


def test_the_record_is_in_the_state_volume():
    """#250 F12, F13: the record is in node-a's state directory, the state volume's mount."""
    node_a = yaml.safe_load(g.COMPOSE_FILE.read_text(encoding="utf-8"))["services"]["node-a"]
    target = next(v["target"] for v in node_a["volumes"] if v.get("source") == g.STATE_VOLUME)
    assert str(PurePosixPath(g.INITIALISED).parent) == g.STATE_DIR == target
    assert g.FIRST_INIT[:2] == ("python", "-c")
    assert repr(g.STATE_DIR) in g.FIRST_INIT[-1]


@pytest.mark.skipif(os.name == "nt", reason="O_NOFOLLOW and symlinks are POSIX; node-a is Linux")
def test_the_first_init_program_does_what_it_says(tmp_path):
    """`up`'s program in node-a with a stand-in init-state (#250 F14, F16), which gets the
    environment the JSON on standard input holds, a line break in a value too (#284 F7), and
    nothing of the program's own environment (#284 F13, F14)."""
    state = tmp_path / "state"
    state.mkdir()
    record = state / ".ppe-initialised"
    runs = tmp_path / "runs"
    stand_in = (
        "import os, pathlib, sys; "
        "os.environ.get('MULTI') == 'a\\nb' or sys.exit('MULTI lost'); "
        "os.environ.get('LONG') == 'z' * 9 or sys.exit('LONG lost'); "
        "'IMAGE_DEFAULT' in os.environ and sys.exit('an image default leaked'); "
        f"pathlib.Path({str(runs)!r}).open('a').write('x'); "
        f"pathlib.Path({str(state / 'node-state.json')!r}).write_text('{{}}'); "
        "sys.exit(int(sys.argv[1]))"
    )

    def py(arg: str, init_exit: int = 0, carried: str = "") -> subprocess.CompletedProcess:
        code = g.first_init_script(str(state), ("-c", stand_in, str(init_exit)))
        carried = carried or json.dumps({**os.environ, "MULTI": "a\nb", "LONG": "z" * 9})
        # An image default, as Docker merges into the run's environment (#284 F14).
        env = {**os.environ, "IMAGE_DEFAULT": "x"}
        return subprocess.run(
            [sys.executable, "-c", code, arg], capture_output=True, text=True, env=env,
            input=carried,
        )  # fmt: skip

    def inits() -> int:
        return len(runs.read_text()) if runs.exists() else 0

    # A failed init-state: no record, so the next run finishes it.
    r = py("new", init_exit=1)
    assert r.returncode != 0 and "init-state exited 1" in r.stderr
    assert not record.exists() and inits() == 1
    r = py("new")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "initialised", r.stderr
    assert record.is_file() and not record.is_symlink() and inits() == 2
    r = py("existing")
    assert (r.returncode, r.stdout, inits()) == (0, "kept\n", 2)
    # Anything but an object of strings on standard input stops it before init-state.
    for bad in ("[]", '{"A": 1}'):
        r = py("new", carried=bad)
        assert r.returncode != 0 and "not an object of strings" in r.stderr and inits() == 2
    # A malformed record: anything but a regular file stops it, and init-state is not run.
    for make in (record.mkdir, lambda: record.symlink_to(tmp_path / "elsewhere")):
        record.unlink() if record.is_symlink() or record.is_file() else record.rmdir()
        make()
        r = py("new")
        assert r.returncode != 0 and "not a regular file" in r.stderr, r.stdout
        assert inits() == 2 and not (tmp_path / "elsewhere").exists()
    record.unlink()
    # An older volume (no label): with its state lost, it is left offline; with a state, it is
    # rechecked and recorded.
    (state / "node-state.json").unlink()
    r = py("existing")
    assert r.returncode != 0 and "stays offline" in r.stderr
    assert inits() == 2 and not record.exists() and not (state / "node-state.json").exists()
    (state / "node-state.json").write_text("{}")
    r = py("existing")
    assert r.returncode == 0 and r.stdout.splitlines()[-1] == "initialised"
    assert record.is_file() and inits() == 3


def test_up_leaves_an_initialised_state_volume_alone(isolated, good, monkeypatch, capsys):
    """TD-slice-4c §9: an `up` that finds the record runs no init-state (SPEC REQ-19a), even
    with the state file gone."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert "init-state: created" in capsys.readouterr().out
    docker.calls.clear()
    docker.written = False  # the state is lost; the record is not
    assert g.main(["up", "--ci"]) == 0
    assert not any("init-state" in c for c in docker.calls)
    assert not docker.written
    first = ["config", "create", "ps", "start"]
    assert docker.compose_verbs() == first + ["exec"] * len(g.MODELS)
    assert not any(c[:3] == ("docker", "volume", "create") for c in docker.calls)
    assert g.main(["purge", "--ci"]) == 0
    # The volumes went; then the marks are listed before the state volume is checked (#250 F42).
    assert "--volumes" in docker.calls[-4] and "--filter" in docker.calls[-2]
    assert not docker.recorded and not docker.marks


@pytest.mark.parametrize("case", ["finished", "cut-short", "pruned-early"])
def test_a_labelled_volume_without_its_pending_mark_is_never_initialised(
    isolated, good, monkeypatch, capsys, case
):
    """#250 F30: a labelled volume without its mark is never initialised: `up` stops until
    a purge."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    if case == "pruned-early":
        docker.interrupt_at = "check"
        with pytest.raises(KeyboardInterrupt):
            g.main(["up", "--ci"])
        assert docker.marks == {g.PENDING_MARK + docker.nonce}
        docker.interrupt_at = None
        docker.marks.clear()  # a prune
    else:
        assert g.main(["up", "--ci"]) == 0
        assert g.NONCE.fullmatch(docker.nonce) and not docker.marks and docker.recorded
    if case == "cut-short":
        docker.marks.add(g.PENDING_MARK + docker.nonce)
        assert g.main(["up", "--ci"]) == 0
        assert not docker.marks
    docker.written = docker.recorded = False  # the volume's files are lost
    docker.calls.clear()
    for _ in range(2):
        assert g.main(["up", "--ci"]) == 1
        assert "stays offline" in capsys.readouterr().err
        assert [c[-1] for c in docker.calls if c[:2] == ("docker", "run")][-1] == "existing"
        assert not any("init-state" in c for c in docker.calls)
        assert not docker.written and not docker.recorded
    nonce = docker.nonce
    assert g.main(["purge", "--ci"]) == 0
    assert not docker.marks and not docker.volumes
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.nonce != nonce and not docker.marks


def test_a_mark_removed_during_the_first_init_does_not_fail_up(isolated, good, monkeypatch):
    """#250 F30: a mark removed after `up` read it goes with `--force`, so `up` succeeds."""
    docker = FakeDocker(good)
    docker.during_first_init = docker.marks.clear
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert docker.recorded and not docker.marks
    assert ("docker", "volume", "rm", "--force", g.PENDING_MARK + docker.nonce) in docker.calls
    assert docker.compose_verbs()[:4] == ["config", "create", "ps", "start"]


def test_purge_removes_only_the_project_s_marks(isolated, good, monkeypatch):
    """#250 F34: `purge` removes only a true mark (name, nonce and project agree), never a
    declared volume."""
    declared = g.PENDING_MARK + "2" * 16
    good["volumes"]["kept"] = {"external": True, "name": declared}
    docker = FakeDocker(good)
    docker.marks.add(g.PENDING_MARK + "3" * 16)
    docker.lookalikes = [
        f"{g.PENDING_MARK}{'1' * 16}\t{'1' * 16}\tother",  # another project's
        f"{g.PENDING_MARK}cache\tcache\t{g.PROJECT}",  # no nonce
        f"{g.PENDING_MARK}{'4' * 16}\t{'5' * 16}\t{g.PROJECT}",
        f"{g.PENDING_MARK}{'6' * 16}\t\t{g.PROJECT}",  # no nonce label value
        f"{declared}\t{'2' * 16}\t{g.PROJECT}",  # declared external
    ]
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["purge", "--ci"]) == 0
    removed = [c[-1] for c in docker.calls if c[:3] == ("docker", "volume", "rm")]
    assert removed == [g.PENDING_MARK + "3" * 16]


@pytest.mark.parametrize("nonce", ["1", "", "0" * 15 + "g", 7])
def test_a_malformed_first_init_label_stops_up(isolated, good, monkeypatch, capsys, nonce):
    docker = FakeDocker(good)
    docker.volumes.add(g.STATE_NAME)
    docker.labelled, docker.nonce = True, nonce
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert f"{g.FIRST_INIT_LABEL} label is {nonce!r}" in err and "purge the PPE" in err
    assert ("docker", "rm", "--force", "node-a-0") in docker.calls
    assert not any(c[:2] == ("docker", "run") for c in docker.calls)


def test_a_purge_that_leaves_the_state_volume_keeps_its_mark(isolated, good, monkeypatch):
    """#250 F30: a purge that fails with the state volume in use keeps its pending mark."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    docker.interrupt_at = "check"
    with pytest.raises(KeyboardInterrupt):
        g.main(["up", "--ci"])
    docker.interrupt_at = None
    docker.in_use = True
    assert g.main(["purge", "--ci"]) == 1
    assert docker.marks == {g.PENDING_MARK + docker.nonce}
    docker.in_use = False
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.recorded and not docker.marks


def test_a_purge_keeps_the_marks_while_an_overlapping_up_s_volume_exists(
    isolated, good, monkeypatch
):
    """#250 F30: a purge removes no mark while a state volume exists, so an overlapping `up`
    keeps its mark."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    rmtree = shutil.rmtree
    docker.marks.add(g.PENDING_MARK + "1" * 16)
    real = docker.__call__

    def overlapping(*cmd, capture=False, input=None):
        out = real(*cmd, capture=capture, input=input)
        if cmd[:3] == ("docker", "volume", "ls") == docker.calls[-2][:3]:
            docker.volumes.add(g.STATE_NAME)
            out += f"{g.STATE_NAME}\t{g.PROJECT}\n"
        return out

    monkeypatch.setattr(g, "run", overlapping)
    monkeypatch.setattr(g.shutil, "rmtree", rmtree)
    assert g.main(["purge", "--ci"]) == 0
    assert docker.marks == {g.PENDING_MARK + "1" * 16}


def test_an_existing_state_volume_with_a_bind_device_stops_up(isolated, good, monkeypatch, capsys):
    """#250 F33, #285: a state volume made with a bind device before the rule, or any
    other driver options, is not reused."""
    docker = FakeDocker(good)
    docker.volumes.add(g.STATE_NAME)
    docker.options[g.STATE_NAME] = {"type": "none", "o": "bind", "device": "/x"}
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert (
        f"volume {g.STATE_VOLUME}: {g.STATE_NAME} exists already with driver options that "
        "differ from the checked ones in device, o, type" in err
    )
    assert "keeps the files at its bind device" in err
    assert "/x" not in err
    assert docker.compose_verbs() == ["config"]


@pytest.mark.parametrize("answer", ["", "True\n", "kept and more\n", "initialised\nxyz\n"])
def test_an_unexpected_record_check_answer_stops_up(isolated, good, monkeypatch, capsys, answer):
    """Only a last line of `kept` or `initialised` is taken from the first-init step;
    anything else is an error, and node-a is not restarted."""
    docker = FakeDocker(good)
    docker.record_answer = answer
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert "the state volume's first-init step printed" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config", "create", "ps"]


@pytest.mark.parametrize(
    ("where", "resumed"),
    [("up", True), ("check", True), ("init-state", True), ("record", True), ("restart", False)],
)
def test_an_interrupted_first_up_is_finished_by_the_next(
    isolated, good, monkeypatch, where, resumed
):
    """#250 F27-B: `up` killed before the record: the next `up` runs init-state once, the one
    after none. Killed after the record, the next runs none."""
    docker = FakeDocker(good)
    docker.interrupt_at = where
    monkeypatch.setattr(g, "run", docker)
    with pytest.raises(KeyboardInterrupt):
        g.main(["up", "--ci"])
    assert f"{g.PROJECT}_{g.STATE_VOLUME}" in docker.volumes
    assert docker.recorded != resumed
    docker.interrupt_at = None
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == int(resumed)
    assert docker.recorded and docker.written
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert not any("init-state" in c for c in docker.calls)


@pytest.mark.parametrize("fail", ["up", "init-state"])
@pytest.mark.parametrize("earlier", [False, True])
def test_a_failed_up_rolls_nothing_back(isolated, good, monkeypatch, fail, earlier):
    """#250 F2: init-state can write the state and still fail, so a failed `up` removes and
    records nothing; the next finishes it."""
    docker = FakeDocker(good)
    if earlier:  # an earlier `up` made the volume and its pending mark, and was cut short
        docker.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
        docker.labelled = True
        docker.marks.add(g.PENDING_MARK + docker.nonce)
    docker.fail_init = fail == "init-state"
    docker.fail_at = None if docker.fail_init else fail
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert not any(c[:3] == ("docker", "volume", "rm") for c in docker.calls)
    assert "down" not in docker.compose_verbs()
    assert f"{g.PROJECT}_{g.STATE_VOLUME}" in docker.volumes
    assert not docker.recorded
    assert docker.written == docker.fail_init
    docker.fail_init, docker.fail_at = False, None
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.recorded and docker.written


def test_a_volume_from_before_the_record_is_rechecked_once(isolated, good, monkeypatch, capsys):
    """An older `up`'s initialised volume, with no record: rechecked and recorded once."""
    docker = FakeDocker(good)
    docker.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
    docker.written = True
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert "init-state: already initialised, left unchanged" in capsys.readouterr().out
    assert docker.recorded
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert not any("init-state" in c for c in docker.calls)


def test_an_older_volume_with_lost_state_stays_offline(isolated, good, monkeypatch, capsys):
    """#250 F14: an older `up`'s volume (no label, no record) with its state lost stops `up`
    without init-state, every time (SPEC REQ-19a); a purge starts it afresh."""
    docker = FakeDocker(good)
    docker.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
    monkeypatch.setattr(g, "run", docker)
    for _ in range(2):
        assert g.main(["up", "--ci"]) == 1
        assert "stays offline" in capsys.readouterr().err
        assert not any("init-state" in c for c in docker.calls)
        assert not docker.written and not docker.recorded
    assert g.main(["purge", "--ci"]) == 0
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.labelled and docker.recorded and docker.written


def test_a_malformed_record_stops_up(isolated, good, monkeypatch, capsys):
    """#250 F16: a record that is not a regular file stops `up`; node-a is not restarted."""
    docker = FakeDocker(good)
    docker.malformed = True
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert "not a regular file" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config", "create", "ps"]
    assert not docker.written


def test_a_purge_between_creating_the_volume_and_compose_up_strands_nothing(
    isolated, good, monkeypatch, capsys
):
    """#250 F17: a purge between `up`'s create and `compose up`: `compose up` fails, as the
    volume is external; the next `up` starts afresh."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)

    def purge():
        assert g.main(["purge", "--ci"]) == 0

    docker.after_create = purge
    assert g.main(["up", "--ci"]) == 1
    assert "external volume not found" in capsys.readouterr().err
    assert f"{g.PROJECT}_{g.STATE_VOLUME}" not in docker.volumes
    assert not docker.written and not docker.recorded
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.labelled and docker.recorded and docker.written


def test_a_volume_replaced_after_its_label_is_read_is_not_initialised(
    isolated, good, monkeypatch, capsys
):
    """#250 F18: volume and node-a replaced after the label is read: the exec fails, and the
    replacement stays offline."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)

    def replace():
        assert g.main(["purge", "--ci"]) == 0
        docker.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
        docker.generation += 1

    docker.after_inspect = replace
    assert g.main(["up", "--ci"]) == 1
    assert "No such container" in capsys.readouterr().err
    assert not docker.labelled and not docker.written and not docker.recorded
    assert g.main(["up", "--ci"]) == 1
    assert "stays offline" in capsys.readouterr().err
    assert not docker.written and not docker.recorded


def test_a_bind_backed_volume_s_device_is_made_and_purged(isolated, good, monkeypatch):
    """#250 F21: `up` makes a bind device inside ppe/data/, `purge` deletes it, `up` makes it
    again. F19, F33: the state volume uses the configured driver and Docker's storage."""
    device = isolated / "data" / "v"
    opts = {"type": "none", "o": "bind", "device": str(device)}
    good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    good["volumes"][g.STATE_VOLUME] = {"driver": "local"}
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert device.is_dir()
    made = next(
        c for c in docker.calls if c[:3] == ("docker", "volume", "create") and c[-1] == g.STATE_NAME
    )
    assert made[-3:] == ("--driver", "local", g.STATE_NAME)
    (device / "file").write_text("x", encoding="utf-8")
    assert g.main(["purge", "--ci"]) == 0
    assert not device.exists()  # its files went with ppe/data/
    assert g.main(["up", "--ci"]) == 0
    assert device.is_dir() and not any(device.iterdir())


def test_a_purge_after_compose_s_check_strands_nothing(isolated, good, monkeypatch, capsys):
    """#250 F17, F23: a purge between Compose's check and the mount leaves Docker's unlabelled
    volume: `up` stops, the next refuses it until removed by hand, then one starts afresh."""
    docker = FakeDocker(good)
    docker.at_mount = lambda: g.main(["purge", "--ci"])
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert f"{g.STATE_NAME} has no Compose project label" in capsys.readouterr().err
    assert ("docker", "rm", "--force", "node-a-2") in docker.calls
    assert not any(
        c[:3] == ("docker", "volume", "rm") and c[-1] == g.STATE_NAME for c in docker.calls
    )
    assert docker.volumes == {g.STATE_NAME} and docker.bare
    assert not docker.written and not docker.recorded
    assert not any("init-state" in c for c in docker.calls)
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 1
    assert "exists already and belongs to no Compose project" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config"] and docker.bare
    docker("docker", "volume", "rm", g.STATE_NAME)  # by hand
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.labelled and docker.recorded and docker.written
    assert g.main(["purge", "--ci"]) == 0
    assert not docker.volumes and not docker.marks and not (isolated / "data").exists()


@pytest.mark.parametrize(
    ("labels", "why"),
    [
        (None, "has no Compose project label"),  # `volume create` reused a bare volume
        ("", "has no Compose project label"),  # some labels, none Compose's
        ("other", "belongs to other"),
    ],
)
def test_a_volume_create_reused_is_never_initialised_or_removed(
    isolated, good, monkeypatch, capsys, labels, why
):
    """#250 F23, F28: another's volume that `docker volume create` reused: `up` removes
    node-a's container and stops, with no first init, and leaves the volume."""
    docker = FakeDocker(good)

    def reused():
        docker.labelled = False
        if labels is None:
            docker.bare = True
        else:
            docker.foreign[f"volume {g.STATE_NAME}"] = labels

    docker.after_create = reused
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert f"{g.STATE_NAME} {why}" in capsys.readouterr().err
    assert ("docker", "rm", "--force", "node-a-1") in docker.calls
    assert not any(c[:3] == ("docker", "volume", "rm") for c in docker.calls)
    assert not any(c[:2] == ("docker", "run") for c in docker.calls)
    assert docker.volumes == {g.STATE_NAME} and not docker.recorded and not docker.written


def test_compose_ps_must_name_one_node_a(isolated, good, monkeypatch, capsys):
    docker = FakeDocker(good)
    real = docker.__call__

    def ps(*cmd, capture=False):
        if cmd[6:7] == ("ps",):
            docker.calls.append(cmd)
            return ""
        return real(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", ps)
    assert g.main(["up", "--ci"]) == 1
    assert "named 0 node-a containers" in capsys.readouterr().err
    assert not docker.written


def test_a_late_first_init_cannot_record_a_replacement_volume(isolated, good, monkeypatch):
    """#250 F15: A's record lands in A's volume, gone with it, so B's replacement volume has
    none and the next `up` initialises it."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)

    def purge_then_cut_short_up():
        assert g.main(["purge", "--ci"]) == 0
        docker.interrupt_at = "init-state"
        with pytest.raises(KeyboardInterrupt):
            g.main(["up", "--ci"])
        docker.interrupt_at = None

    docker.during_first_init = purge_then_cut_short_up
    assert g.main(["up", "--ci"]) == 1
    assert docker.labelled and not docker.recorded and not docker.written
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.recorded and docker.written


def test_a_windows_cli_s_purge_names_every_volume_by_name_only(isolated, good, monkeypatch):
    """#366 (F1): a Windows CLI proves no bind, so purge keeps no device to name and lists each
    stored volume by name; no device or option value is repeated. Runs on every platform."""
    stored = {
        f"{g.PROJECT}_w": ("local", {"type": "none", "o": "bind", "device": "/elsewhere/w"}),
        f"{g.PROJECT}_c": ("local", {"type": "cifs", "o": "password=s3cret", "device": "//h/s"}),
    }
    good["volumes"] = {k.removeprefix(f"{g.PROJECT}_"): {"name": k} for k in stored}
    monkeypatch.setattr(g, "_WINDOWS", True)
    monkeypatch.setattr(g, "existing", lambda kind: {n: g.PROJECT for n in stored})
    monkeypatch.setattr(g, "volume_driver", lambda n: stored[n][0])
    monkeypatch.setattr(g, "volume_options", lambda n: stored[n][1])
    kept, other = g.kept_devices(good)
    assert kept == []
    assert sorted(other) == sorted(stored)


@pytest.mark.skipif(os.name == "nt", reason="a Windows tmp path is no POSIX path (#366)")
def test_purge_names_a_non_bind_volume_without_its_options(isolated, good, monkeypatch):
    """#353: a CIFS volume's share path is no bind device and is never printed; a real bind
    outside ppe/data/ is still named as kept (#250 F21)."""
    config = good
    stored = {
        f"{g.PROJECT}_v": (
            "local",
            {"type": "cifs", "o": "addr=h.example,password=s3cret", "device": "//h.example/share"},
        ),
        f"{g.PROJECT}_w": ("local", {"type": "none", "o": "bind", "device": "/elsewhere/w"}),
        f"{g.PROJECT}_x": ("local", {}),
        f"{g.PROJECT}_y": ("local", {"type": "ext4", "o": "rbind", "device": "/elsewhere/y"}),
        f"{g.PROJECT}_z": ("local", {"type": "none", "o": "bind", "device": str(g.DATA_DIR / "z")}),
        # #353 F1: share-shaped devices with a bind flag are never printed
        f"{g.PROJECT}_s1": ("local", {"type": "cifs", "o": "bind", "device": "//h.example/share"}),
        f"{g.PROJECT}_s2": ("local", {"type": "nfs", "o": "bind", "device": "h.example:/export"}),
        # #353 F2: the `none` placeholder and a remount-only option are no proof of a bind
        f"{g.PROJECT}_n": ("local", {"type": "none", "o": "bind", "device": "none"}),
        f"{g.PROJECT}_r": ("local", {"type": "none", "o": "bind,remount", "device": "/x/r"}),
        f"{g.PROJECT}_rel": ("local", {"type": "none", "o": "bind", "device": "rel/path"}),
        # #354 F1-F3: a colon in a POSIX path and three leading slashes are real binds; a lone
        # leading backslash is a relative name on Linux
        f"{g.PROJECT}_c": ("local", {"type": "none", "o": "bind", "device": "/archive/ppe:old"}),
        f"{g.PROJECT}_t": ("local", {"type": "none", "o": "bind", "device": "///archive/ppe-old"}),
        f"{g.PROJECT}_b": ("local", {"type": "none", "o": "bind", "device": "\\archive\\b"}),
    }
    config["volumes"] = {k.removeprefix(f"{g.PROJECT}_"): {"name": k} for k in stored}
    monkeypatch.setattr(g, "existing", lambda kind: {n: g.PROJECT for n in stored})
    monkeypatch.setattr(g, "volume_driver", lambda n: stored[n][0])
    monkeypatch.setattr(g, "volume_options", lambda n: stored[n][1])
    kept, other = g.kept_devices(config)
    assert sorted(kept) == [
        f"{g.PROJECT}_c: /archive/ppe:old",
        f"{g.PROJECT}_t: ///archive/ppe-old",
        f"{g.PROJECT}_w: /elsewhere/w",
        f"{g.PROJECT}_y: /elsewhere/y",
    ]
    assert sorted(other) == sorted(
        f"{g.PROJECT}_{k}" for k in ("v", "s1", "s2", "n", "r", "rel", "b")
    )
    assert not any("h.example" in x or "s3cret" in x for x in kept)
    assert not any("none" in x or "/x/r" in x for x in kept)


@pytest.mark.skipif(os.name != "posix", reason="Linux resolves two leading slashes to one")
def test_a_two_slash_local_bind_is_kept_and_named(tmp_path, monkeypatch):
    """#354 F2, F3, F5: `//dir` is `/dir` on Linux, so an existing directory with the `none`
    label is a local bind. A CIFS label, a regular file and a missing path are not, and a
    known non-bind never probes the filesystem."""
    device = "//" + str(tmp_path).lstrip("/")
    opts = {"type": "none", "o": "bind", "device": device}
    assert g._is_bind("local", opts)
    assert g._is_bind("local", {"o": "bind", "device": device})
    assert not g._is_bind("local", {**opts, "type": "cifs"})
    assert not g._is_bind("local", {**opts, "device": "//absent.example/share"})
    plain = tmp_path / "file"
    plain.write_text("x", encoding="utf-8")
    assert not g._is_bind("local", {**opts, "device": "//" + str(plain).lstrip("/")})

    def boom(_):
        raise AssertionError("probed the filesystem")

    monkeypatch.setattr(g.os.path, "isdir", boom)
    assert not g._is_bind("local", {**opts, "o": ""})
    assert not g._is_bind("local", {**opts, "o": "bind,remount"})
    assert not g._is_bind("nfs", opts)


@pytest.mark.parametrize(
    "device",
    ["/x", "///x", "C:\\data\\x", "C:/data/x", "\\\\h\\share\\dir", "//h/share/dir"],
)
def test_a_windows_cli_proves_no_bind(monkeypatch, device):
    """#366: Docker reads the stored options on the daemon's side, and a Windows CLI can't tell
    which daemon that is or probe its paths: a drive-shaped value, a UNC share, a root path
    and a three-slash root all stay name-only."""
    monkeypatch.setattr(g, "_WINDOWS", True)
    assert g._is_bind("local", {"o": "bind", "device": device}) is False


@pytest.mark.parametrize(
    ("device", "expect"),
    [
        ("/x", True),
        ("///x", True),
        ("/x/a:b", True),
        ("C:\\data\\x", False),
        ("C:/data/x", False),
        ("\\\\h\\share\\dir", False),
        ("/\\h/share/dir", True),
        ("x/y", False),
        ("", False),
    ],
)
def test_the_device_is_read_as_a_posix_path_whatever_the_host(monkeypatch, device, expect):
    """#366: the Linux daemon reads the device as a POSIX path: only a leading `/` is a root,
    a drive letter is not, and a backslash is an ordinary filename character."""
    monkeypatch.setattr(g, "_WINDOWS", False)
    assert g._is_bind("local", {"o": "bind", "device": device}) is expect


def test_purge_prints_the_non_bind_volume_by_name_only(isolated, good, monkeypatch, capsys):
    """#353: the purge line for a non-bind volume carries no device and no options."""
    good["volumes"]["v"] = {"name": f"{g.PROJECT}_v"}
    docker = FakeDocker(good)
    docker.volumes.add(f"{g.PROJECT}_v")
    docker.options[f"{g.PROJECT}_v"] = {
        "type": "cifs",
        "o": "addr=h.example,password=s3cret",
        "device": "//h.example/share",
    }
    good["volumes"]["m"] = {"name": f"{g.PROJECT}_m"}
    docker.volumes.add(f"{g.PROJECT}_m")
    # #353 F1: a share device that also carries a bind flag
    docker.options[f"{g.PROJECT}_m"] = {
        "type": "cifs",
        "o": "bind,password=s3cret",
        "device": "//h.example/mixed",
    }
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["purge", "--ci"]) == 0
    err = capsys.readouterr().err
    assert f"removing {g.PROJECT}_v, which is no proven bind of a device" in err
    assert f"removing {g.PROJECT}_m, which is no proven bind of a device" in err
    assert "keeping" not in err
    assert "h.example" not in err and "s3cret" not in err and "//h" not in err


@pytest.mark.parametrize("answer", ["", "[]", "not json"])
def test_unreadable_volume_labels_stop_up(isolated, good, monkeypatch, capsys, answer):
    docker = FakeDocker(good)
    real = docker.__call__

    def labels(*cmd, capture=False):
        if cmd[:3] == ("docker", "volume", "inspect"):
            docker.calls.append(cmd)
            return answer
        return real(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", labels)
    assert g.main(["up", "--ci"]) == 1
    assert "labels came back as" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config", "create", "ps"]


def test_a_volume_with_compose_s_labels_only_is_an_older_one(isolated, good, monkeypatch):
    """#250 F14: Compose's labels without the first-init label: an older `up` made it."""
    docker = FakeDocker(good)
    docker.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
    docker.written = True
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert any(c[:2] == ("docker", "run") and c[-1] == "existing" for c in docker.calls)


@pytest.mark.parametrize("command", ["up", "down", "purge"])
def test_a_volume_without_labels_is_no_one_s(isolated, good, monkeypatch, capsys, command):
    """#250 F23, F24: a state volume, or a network of that name, with no labels may be
    another's. Every command refuses before Compose runs, and leaves it as it is."""
    good["networks"] = {"default": {}, g.STATE_VOLUME: {}}
    good["volumes"][g.STATE_VOLUME] = {}
    docker = FakeDocker(good)
    docker.volumes.add(g.STATE_NAME)
    docker.bare = True
    docker.foreign[f"network {g.STATE_NAME}"] = ""
    monkeypatch.setattr(g, "run", docker)
    assert g.main([command, "--ci"]) == 1
    assert docker.compose_verbs() == ["config"]
    err = capsys.readouterr().err
    for kind in ("network", "volume"):
        assert f"{kind} state-a: {g.STATE_NAME} exists already and belongs to no Compose" in err
    assert docker.volumes == {g.STATE_NAME} and docker.bare
    assert not any("init-state" in c for c in docker.calls)


def test_a_volume_without_labels_this_up_did_not_create_is_left(
    isolated, good, monkeypatch, capsys
):
    """#250 F23: an unlabelled volume this `up` did not create is left as it is."""
    docker = FakeDocker(good)
    docker.volumes.add(g.STATE_NAME)
    docker.labelled = docker.written = docker.recorded = True

    def replace():
        docker.volumes.clear()
        docker.written = docker.recorded = docker.labelled = False

    docker.at_mount = replace
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert f"{g.STATE_NAME} has no Compose project label" in err
    assert f"remove it with `docker volume rm {g.STATE_NAME}`" in err
    assert docker.volumes == {g.STATE_NAME} and docker.bare
    assert ("docker", "rm", "--force", "node-a-1") in docker.calls
    assert not any(c[:3] == ("docker", "volume", "rm") for c in docker.calls)
    assert not any(c[:3] == ("docker", "volume", "create") for c in docker.calls)
    assert not any("init-state" in c for c in docker.calls)


@pytest.mark.skipif(os.name == "nt", reason="a Windows tmp path is no POSIX path (#366)")
def test_another_checkout_s_purge_keeps_and_names_the_bind_device(
    isolated, good, monkeypatch, capsys, tmp_path
):
    """#250 F21: B's purge removes A's bind-backed volume but names A's device as kept; A's
    own purge deletes it."""
    device = isolated / "data" / "v"
    opts = {"type": "none", "o": "bind", "device": str(device)}
    good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    (device / "file").write_text("x", encoding="utf-8")
    other = tmp_path / "other" / "ppe"
    (other / "data").mkdir(parents=True)
    monkeypatch.setattr(g, "PPE_DIR", other)
    monkeypatch.setattr(g, "DATA_DIR", other / "data")
    old_path, new_path = (json.dumps(str(p))[1:-1] for p in (isolated, other))
    docker.config = json.loads(json.dumps(good).replace(old_path, new_path))
    capsys.readouterr()
    assert g.main(["purge", "--ci"]) == 0
    err = capsys.readouterr().err
    assert f"keeping {g.PROJECT}_v: {os.path.realpath(device)}: another checkout's" in err
    assert not docker.volumes and not (other / "data").exists()
    assert (device / "file").is_file()
    monkeypatch.setattr(g, "PPE_DIR", isolated)
    monkeypatch.setattr(g, "DATA_DIR", isolated / "data")
    docker.config = good
    assert g.main(["up", "--ci"]) == 0
    docker.calls.clear()
    capsys.readouterr()
    assert g.main(["down", "--ci"]) == 0
    assert "keeping" not in capsys.readouterr().err
    assert not any(c[:3] == ("docker", "volume", "inspect") for c in docker.calls)
    assert g.main(["purge", "--ci"]) == 0
    assert "keeping" not in capsys.readouterr().err
    assert not device.exists()


@pytest.mark.parametrize(
    ("answer", "opts"),
    [
        ("null", {}),
        ("{}", {}),
        ('{"o": "bind"}', {"o": "bind"}),
        ('{"device": "/x"}', {"device": "/x"}),
    ],
)
def test_volume_options_reads_the_options(monkeypatch, answer, opts):
    monkeypatch.setattr(g, "run", lambda *cmd, capture=False: answer + "\n")
    assert g.volume_options(g.STATE_NAME) == opts


@pytest.mark.parametrize("answer", ["", "[]", "not json", '["password=s3cret"]', "password=s3cret"])
def test_unreadable_volume_options_stop_purge(monkeypatch, answer):
    """#285 F1: the answer, which may hold a mount password, is not repeated."""
    monkeypatch.setattr(g, "run", lambda *cmd, capture=False: answer)
    with pytest.raises(g.GuardError, match="options came back as") as caught:
        g.volume_options(g.STATE_NAME)
    assert "s3cret" not in str(caught.value)


def test_a_bind_device_outside_ppe_data_is_refused(good, ppe):
    """#250 F21: only a device inside ppe/data/, which `purge` deletes, goes with its volume."""
    for where, ok in ((ppe / "state-a", False), (ppe / "data" / "state-a", True)):
        where.mkdir()
        opts = {"type": "none", "o": "bind", "device": str(where)}
        config = change(good, lambda c, o=opts: c["volumes"].update({"v": {"driver_opts": o}}))
        problems = refused(g.resolve_binds(config), ppe)
        assert problems == (
            [] if ok else [f"volume v: bind device {os.path.realpath(where)} is outside ppe/data/"]
        )


@pytest.mark.parametrize(
    ("where", "ok"),
    [
        ("", False),
        ("ollama", False),
        ("ollama/models", False),
        ("capture", False),
        ("metrics", False),
        ("config", False),
        ("keys.json", False),
        ("node", False),  # a service's bind source (CI stages ppe/data/node)
        ("node/sub", False),  # inside one
        ("state", False),  # holding one: state/src is a bind source below
        ("state-a", True),
    ],
)
def test_a_bind_device_of_up_s_own_is_refused(good, ppe, where, ok):
    """#250 F27: a device that is or overlaps ppe/data/, `up`'s paths there or a bind source
    would mix their files."""
    device = ppe / "data" / where
    device.mkdir(parents=True, exist_ok=True)
    for src in ("node", "state/src"):
        (ppe / "data" / src).mkdir(parents=True, exist_ok=True)
    opts = {"type": "none", "o": "bind", "device": str(device)}

    def edit(c):
        c["volumes"]["v"] = {"driver_opts": opts}
        for src in ("node", "state/src"):
            mount = {"type": "bind", "source": str(ppe / "data" / src), "target": f"/{src}"}
            c[S]["dbg-a"].setdefault("volumes", []).append(mount)

    problems = refused(g.resolve_binds(change(good, edit)), ppe)
    assert problems == (
        []
        if ok
        else [
            f"volume v: bind device {os.path.realpath(device)} is ppe/data/, or overlaps "
            "one of up's own paths there (ollama, capture, metrics, config, keys.json) or "
            "a service's "
            "bind source; give it a directory of its own in ppe/data/"
        ]
    )


@pytest.mark.parametrize(
    ("w", "x", "ok"), [("v", "v/x", False), ("v/x", "v", False), ("v", "x", True)]
)
def test_two_volumes_bind_devices_may_not_overlap(good, ppe, w, x, ok):
    """#250 F31: each volume's bind device is a directory of its own; one inside another's
    would mix the two volumes' files."""
    for d in (w, x):
        (ppe / "data" / d).mkdir(parents=True, exist_ok=True)

    def edit(c):
        for key, d in (("w", w), ("x", x)):
            opts = {"type": "none", "o": "bind", "device": str(ppe / "data" / d)}
            c["volumes"][key] = {"driver_opts": opts}

    problems = refused(g.resolve_binds(change(good, edit)), ppe)
    real = [os.path.realpath(ppe / "data" / d) for d in (w, x)]
    expected = f"volumes w and x: their bind devices {real[0]} and {real[1]} overlap"
    assert problems == ([] if ok else [expected])


@pytest.mark.parametrize(
    "edit",
    [
        lambda m: m.update(target="/elsewhere"),
        lambda m: m.update(read_only=True),
        lambda m: m.update(source="cache"),
        lambda m: m.update(type="tmpfs", source=None),
        lambda m: m.update(target="/var/lib/seriatim/sub"),
        lambda m: m.update(volume={"subpath": "x"}),
    ],
)
def test_node_a_must_mount_the_state_volume_at_its_state_directory(good, ppe, edit):
    """#250 F32: node-a mounts the state volume, writable and whole, at the state directory."""
    config = copy.deepcopy(good)
    edit(config[S]["node-a"]["volumes"][0])
    problems = refused(config, ppe)
    # A tmpfs entry is also refused as a `volumes` entry (#284).
    tmpfs = config[S]["node-a"]["volumes"][0]["type"] == "tmpfs"
    assert problems == [
        *(
            [
                "node-a: a tmpfs mount must use the `tmpfs` key, not `volumes`, which "
                "`docker run --volumes-from` cannot copy to the first-init step"
            ]
            if tmpfs
            else []
        ),
        "node-a: it must mount the volume state-a, writable and whole, at /var/lib/seriatim, "
        "and nothing else there or below it",
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"type": "tmpfs", "target": "/var/lib/seriatim/.ppe-initialised"},
        "/x:/var/lib/seriatim",  # the short form
        {"type": "tmpfs", "target": "//var/lib/seriatim/.ppe-initialised"},
        {"type": "tmpfs", "target": "/var/lib/x/../seriatim/node-state.json"},
        {"type": "tmpfs", "target": "var/lib/seriatim"},
    ],
)
def test_nothing_else_may_be_mounted_over_the_state_directory(good, ppe, extra):
    """#250 F32: a second mount there or below it would hide the volume's files."""
    config = copy.deepcopy(good)
    config[S]["node-a"]["volumes"].append(extra)
    assert any(p.startswith("node-a: it must mount") for p in refused(config, ppe))


@pytest.mark.parametrize(
    "tmpfs",
    [
        "/var/lib/seriatim",
        ["/run/seriatim", "/var/lib/seriatim/sub:size=1m"],
        ["//var/lib/seriatim"],
        ["var/lib/seriatim"],
    ],
)
def test_no_tmpfs_key_may_cover_the_state_directory(good, ppe, tmpfs):
    """#284: the `tmpfs` key's targets are mounts too (#250 F32)."""
    config = copy.deepcopy(good)
    config[S]["node-a"]["tmpfs"] = tmpfs
    assert any(p.startswith("node-a: it must mount") for p in refused(config, ppe))


def test_node_a_s_tmpfs_key_elsewhere_is_allowed(good, ppe):
    config = copy.deepcopy(good)
    config[S]["node-a"]["tmpfs"] = ["/run/seriatim", "/var/lib/seriatim-cache:size=1m"]
    assert refused(config, ppe) == refused(good, ppe)


def test_a_tmpfs_volumes_entry_on_node_a_is_refused(good, ppe):
    """#284: `docker run --volumes-from` cannot copy a tmpfs `volumes` entry ("no such
    volume"), so the first-init step would fail; node-a must use the `tmpfs` key."""
    config = copy.deepcopy(good)
    config[S]["node-a"]["volumes"].append({"type": "tmpfs", "target": "/run/seriatim"})
    assert any("must use the `tmpfs` key" in p for p in refused(config, ppe))


def test_node_a_needs_the_state_volume_declared(good, ppe):
    config = copy.deepcopy(good)
    config["volumes"].pop("state-a")
    assert any(p.startswith("node-a: it must mount") for p in refused(config, ppe))


def test_a_bind_mount_without_a_source_holds_no_device(good, ppe):
    """A bind with no source is refused on its own, and is no bind source a device could
    overlap (#250 F27)."""
    device = ppe / "data" / "state-a"
    device.mkdir(parents=True)
    opts = {"type": "none", "o": "bind", "device": str(device)}

    def edit(c):
        c["volumes"]["v"] = {"driver_opts": opts}
        c[S]["dbg-a"]["volumes"] = [{"type": "bind", "target": "/x"}]

    problems = refused(change(good, edit), ppe)
    assert [p for p in problems if "volume v" in p] == []
    assert any(p.startswith("dbg-a: bind mount") for p in problems)


@pytest.mark.parametrize("where", ["", "ollama"])
def test_up_refuses_a_bind_device_of_its_own_before_and_after_a_purge(
    isolated, good, monkeypatch, capsys, where
):
    """#250 F27: a device at ppe/data/ (or ollama/ in it) is refused, before and after a purge."""
    opts = {"type": "none", "o": "bind", "device": str(isolated / "data" / where)}
    good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    for _ in range(2):
        assert g.main(["up", "--ci"]) == 1
        err = capsys.readouterr().err
        assert "is ppe/data/, or overlaps" in err
        assert docker.compose_verbs() == ["config"] and not docker.volumes
        assert g.main(["purge", "--ci"]) == 0
        docker.calls.clear()


@pytest.mark.parametrize(
    ("left", "declared", "driver"),
    [
        ("node", "v", "local"),
        ("node", None, "local"),
        (None, "v", "local"),
        ("v2", "v", "local"),
        ("v", "v", "plugin"),
        ("link", "v", "local"),
    ],
)
def test_a_reused_volume_with_another_driver_or_options_stops_up(
    isolated, good, monkeypatch, capsys, tmp_path, left, declared, driver
):
    """#285: a volume an older configuration made keeps its driver and options when Compose
    reuses it, so its storage (here ppe/data/node, a bind source; a device the checked file
    lacks; another driver; or the checked device named through a symlink, which Docker
    would follow when it mounts) is refused before Compose, and the volume and its device
    are kept."""
    windows = os.name == "nt"
    if windows:
        # a Windows tmp path is no POSIX path, so run the Windows CLI's name-only advice (#366)
        monkeypatch.setattr(g, "_WINDOWS", True)
    data = isolated / "data"
    if declared:
        opts = {"type": "none", "o": "bind", "device": str(data / declared)}
        good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    else:
        good["volumes"]["v"] = {"driver": "local"}
    name = f"{g.PROJECT}_v"
    docker = FakeDocker(good)
    docker.volumes.add(name)
    docker.drivers[name] = driver
    if left == "link":
        (data / "v").mkdir(parents=True)
        try:
            (tmp_path / "link").symlink_to(data)
        except OSError:
            pytest.skip("symlinks not permitted")
        device = str(tmp_path / "link" / "v")
    elif left:
        (data / left).mkdir(parents=True)
        device = str(data / left)
    if left:
        docker.options[name] = {"type": "none", "o": "bind", "device": device}
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert f"volume v: {name} exists already with " in err
    assert (f"driver {driver}, not the checked local" in err) == (driver != "local")
    assert f"`docker volume rm {name}`" in err
    # #285 F2: only a local bind keeps its files; a managed or other driver's volume is
    # copied out first. F1: the stored device is never printed.
    bind = bool(left) and driver == "local" and not windows
    assert ("keeps the files at its bind device" in err) == bind
    assert ("copy out anything to keep" in err) == (not bind)
    assert not left or device not in err
    assert not declared or str(data / declared) not in err
    assert docker.compose_verbs() == ["config"]
    assert name in docker.volumes
    assert not any(c[:3] == ("docker", "volume", "rm") for c in docker.calls)
    assert not left or (data / ("v" if left == "link" else left)).is_dir()


def test_a_reused_volume_s_refusal_names_options_but_not_their_values(
    isolated, good, monkeypatch, capsys
):
    """#285 F1, F2: an older CIFS volume's password stays out of the refusal, which names the
    options that differ and, since removing it may delete what it holds, says to copy it out."""
    data = isolated / "data"
    (data / "v").mkdir(parents=True)
    opts = {"type": "none", "o": "bind", "device": os.path.realpath(data / "v")}
    good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    name = f"{g.PROJECT}_v"
    docker = FakeDocker(good)
    docker.volumes.add(name)
    docker.options[name] = {"type": "cifs", "o": "username=u,password=s3cret", "device": "//s/x"}
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    assert "differ from the checked ones in device, o, type" in err
    assert "s3cret" not in err
    assert "//s/x" not in err
    assert "copy out anything to keep" in err
    assert "keeps the files" not in err


@pytest.mark.parametrize("fstype", ["none", "ext4", ""])
@pytest.mark.parametrize("flags", ["bind", "rbind", "rw,rbind"])
def test_the_recovery_advice_treats_a_recursive_bind_as_a_bind(flags, fstype):
    """#285 F2/F3: Docker parses `rbind` as a bind, unmounts it before removing the volume, and
    so keeps the device's files; Linux ignores the stored filesystem type for a bind, so
    `ext4` with `bind` is one too. The advice does not tell the operator to copy them out."""
    opts = {"type": fstype, "o": flags, "device": "/x"}
    advice = g._rm_advice("v", "local", opts)
    assert "keeps the files at its bind device" in advice
    assert "copy out" not in advice
    assert "copy out anything to keep" in g._rm_advice("v", "local", {"o": "ro", "device": "/x"})


def test_a_reused_volume_with_the_checked_driver_and_options_starts(isolated, good, monkeypatch):
    """#285: a volume with the checked driver and options is reused, and so is one of
    Docker's own storage declared with none; `up` makes the checked ones so on a rerun."""
    data = isolated / "data"
    (data / "v").mkdir(parents=True)
    opts = {"type": "none", "o": "bind", "device": os.path.realpath(data / "v")}
    good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    good["volumes"]["w"] = {}
    docker = FakeDocker(good)
    docker.volumes |= {f"{g.PROJECT}_v", f"{g.PROJECT}_w"}
    docker.options[f"{g.PROJECT}_v"] = dict(opts)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert g.main(["up", "--ci"]) == 0


def test_the_reuse_check_leaves_others_volumes_to_the_ownership_check(monkeypatch):
    """#285: another owner's volume, or an unlabelled one, is `ownership_refusals`' to name,
    so it is not inspected here."""
    config = {"volumes": {"theirs": {}, "bare": {}, "absent": {}}}
    found = {f"{g.PROJECT}_theirs": "other", f"{g.PROJECT}_bare": ""}
    calls = []
    monkeypatch.setattr(g, "existing", lambda kind: found)
    monkeypatch.setattr(g, "run", lambda *cmd, capture=False: calls.append(cmd) or "{}")
    assert g.reused_volume_refusals(config) == []
    assert calls == []


@pytest.mark.parametrize("file", ["state-a", "parent"])
def test_a_file_at_the_bind_device_stops_up(isolated, good, monkeypatch, capsys, file):
    """#250 F29: a file at or above the bind device's path is a guard error, before Compose."""
    data = isolated / "data"
    device = data / "parent" / "state-a" if file == "parent" else data / "state-a"
    data.mkdir(exist_ok=True)
    (data / file).write_text("x")
    opts = {"type": "none", "o": "bind", "device": str(device)}
    good["volumes"]["v"] = {"driver": "local", "driver_opts": opts}
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert "cannot be a directory" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config"] and not (data / "keys.json").exists()


def test_a_failed_first_init_keeps_what_it_wrote(isolated, good, monkeypatch, capsys):
    """#250 F2 (round 3): the state init-state wrote before it failed is only rechecked by
    the next `up`, which keeps it."""
    docker = FakeDocker(good)
    docker.fail_init = True
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    docker.fail_init = False
    capsys.readouterr()
    assert g.main(["up", "--ci"]) == 0
    assert "init-state: already initialised, left unchanged" in capsys.readouterr().out
    assert docker.written and docker.recorded


def test_a_failed_restart_after_init_keeps_the_state(isolated, good, monkeypatch):
    """#250 F2: once init-state has succeeded and the record is written, a failed restart of
    node-a rolls nothing back; the next `up` leaves the volume alone."""
    docker = FakeDocker(good)
    docker.fail_at = "restart"
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert not any(
        c[:3] == ("docker", "volume", "rm") and c[-1] == g.STATE_NAME for c in docker.calls
    )
    assert docker.compose_verbs()[-1] == "start"
    assert docker.recorded
    docker.fail_at = None
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert not any("init-state" in c for c in docker.calls)


def test_a_purge_overlapping_a_first_up_strands_nothing(isolated, good, monkeypatch):
    """#250 F12: an `up` killed before init-state during a purge: the record is in the
    volume, not ppe/data/, so the next `up` still initialises it."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    rmtree = shutil.rmtree
    overlapped = []

    def up_cut_short_first(path, *args, **kwargs):
        if Path(path) == isolated / "data" and not overlapped:
            overlapped.append(path)
            docker.interrupt_at = "init-state"
            with pytest.raises(KeyboardInterrupt):
                g.main(["up", "--ci"])
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(g.shutil, "rmtree", up_cut_short_first)
    assert g.main(["purge", "--ci"]) == 0
    assert overlapped
    assert f"{g.PROJECT}_{g.STATE_VOLUME}" in docker.volumes
    assert not (isolated / "data").exists()
    monkeypatch.setattr(g.shutil, "rmtree", rmtree)
    docker.interrupt_at = None
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.recorded and docker.written


def test_an_interrupted_first_up_is_finished_from_another_checkout(
    isolated, good, monkeypatch, tmp_path
):
    """#250 F13: the volume and its record are the daemon's project's: a second checkout's
    `up` finishes a cut-short one, and a third leaves the volume alone."""
    docker = FakeDocker(good)
    docker.interrupt_at = "init-state"
    monkeypatch.setattr(g, "run", docker)
    with pytest.raises(KeyboardInterrupt):
        g.main(["up", "--ci"])
    other = tmp_path / "other" / "ppe"
    (other / "data").mkdir(parents=True)
    (other / "node.toml").write_text(NODE_TOML, encoding="utf-8")
    monkeypatch.setattr(g, "PPE_DIR", other)
    monkeypatch.setattr(g, "DATA_DIR", other / "data")
    # Swap the paths as JSON string bodies: on Windows `json.dumps` escapes each `\`.
    old_path, new_path = (json.dumps(str(p))[1:-1] for p in (isolated, other))
    docker.config = json.loads(json.dumps(good).replace(old_path, new_path))
    assert old_path not in json.dumps(docker.config)
    docker.interrupt_at = None
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert sum("init-state" in c for c in docker.calls) == 1
    assert docker.recorded and docker.written
    monkeypatch.setattr(g, "PPE_DIR", isolated)
    monkeypatch.setattr(g, "DATA_DIR", isolated / "data")
    docker.config = good
    docker.calls.clear()
    assert g.main(["up", "--ci"]) == 0
    assert not any("init-state" in c for c in docker.calls)


@pytest.mark.parametrize("command", ["up", "down", "purge"])
@pytest.mark.parametrize(("kind", "key"), [("volume", "state-a"), ("network", "default")])
@pytest.mark.parametrize("owner", ["other", ""])
def test_a_resource_of_another_project_stops_every_command(
    isolated, good, monkeypatch, capsys, command, kind, key, owner
):
    """#250 F1: a volume or network with this project's name but another owner (or none) is
    neither reused by `up` nor removed by `down` or `purge`."""
    good.setdefault(kind + "s", {}).setdefault(key, {})
    docker = FakeDocker(good)
    docker.foreign[f"{kind} {g.PROJECT}_{key}"] = owner
    monkeypatch.setattr(g, "run", docker)
    (isolated / "data" / "ollama").mkdir(parents=True)
    assert g.main([command, "--ci"]) == 1
    assert docker.compose_verbs() == ["config"]
    err = capsys.readouterr().err
    assert f"{kind} {key}: {g.PROJECT}_{key} exists already and belongs to" in err
    assert (owner or "no Compose project") in err
    assert (isolated / "data" / "ollama").exists()


def test_purge_keeps_the_data_while_a_volume_survives(isolated, good, monkeypatch, capsys):
    """#250 F3: a purge leaving a volume in use (Compose only warns) fails, keeping ppe/data/."""
    docker = FakeDocker(good)
    docker.volumes.add(f"{g.PROJECT}_{g.STATE_VOLUME}")
    (isolated / "data" / "ollama").mkdir()
    docker.in_use = True
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["purge", "--ci"]) == 1
    assert "volumes left after down (in use?): seriatim-ppe_state-a" in capsys.readouterr().err
    assert (isolated / "data" / "ollama").exists()
    docker.in_use = False
    assert g.main(["purge", "--ci"]) == 0
    assert not (isolated / "data").exists()


def test_a_failed_checked_write_leaves_no_directory(ppe, monkeypatch):
    """#250 F7: the private directory goes if the write fails."""
    monkeypatch.setattr(g.tempfile, "tempdir", str(ppe.parent))
    before = set(ppe.parent.iterdir())

    def refused(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(g, "open", refused, raising=False)
    with pytest.raises(OSError, match="disk full"):
        g.write_checked({})
    assert set(ppe.parent.iterdir()) == before


def test_an_external_network_or_volume_is_not_a_namespace_refusal():
    """External ones are refused by their own rule; Compose never removes them, so down
    and purge need not refuse them."""
    config = {
        "networks": {"x": {"external": True, "name": "x"}},
        "volumes": {"v": {"external": True, "name": "v"}},
    }
    assert g.namespace_refusals(config) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_up_starts_from_a_private_0600_file(isolated, good, monkeypatch):
    """#28 item 5: the checked file is in a fresh private directory, mode 0600."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    assert docker.started["mode"] == 0o600
    assert docker.started["dir_mode"] == 0o700
    assert not str(docker.started["path"]).startswith(str(isolated))


def test_up_refuses_a_file_changed_after_the_check(isolated, good, monkeypatch, capsys):
    """#28 item 5: the hash is checked again just before `compose up`."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    write = g.write_checked

    def tampered(config):
        path, digest = write(config)
        path.write_text(json.dumps({**config, "x": 1}))
        return path, digest

    monkeypatch.setattr(g, "write_checked", tampered)
    assert g.main(["up", "--ci"]) == 1
    assert docker.compose_verbs() == ["config"]
    assert "changed after the guard checked it" in capsys.readouterr().err


def test_up_gives_docker_the_resolved_bind_source(isolated, good, monkeypatch):
    """#28 item 5: Docker gets the real path, not a symlink that could be swapped later."""
    link = isolated / "data" / "ollama-link"
    (isolated / "data" / "ollama").mkdir()
    try:
        link.symlink_to(isolated / "data" / "ollama", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges on this platform")
    good[S]["ollama-a"]["volumes"][0]["source"] = str(link)
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    source = docker.started["config"][S]["ollama-a"]["volumes"][0]["source"]
    assert source == os.path.realpath(isolated / "data" / "ollama")


def test_up_refuses_before_starting_anything(isolated, good, monkeypatch, capsys):
    bad = change(good, lambda c: c[S]["dbg-a"].update(privileged=True))
    docker = FakeDocker(bad)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert docker.compose_verbs() == ["config"]
    assert "refusing to start" in capsys.readouterr().err
    assert list(isolated.parent.glob("seriatim-ppe-*")) == []  # nothing written


@pytest.mark.parametrize(
    "which",
    ["data", "data/ollama", "data/capture", "data/metrics", "data/metrics/textfile", "data/config"],
)
def test_up_refuses_a_symlinked_data_directory_before_touching_it(
    isolated, good, monkeypatch, capsys, tmp_path, which
):
    """Nothing is created or chmod-ed through a data directory that is a symlink."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    elsewhere.chmod(0o755)
    before = elsewhere.stat().st_mode
    link = isolated / which
    link.parent.mkdir(parents=True, exist_ok=True)
    if which == "data":
        shutil.rmtree(link)
    try:
        link.symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges on this platform")
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert "is a symlink" in capsys.readouterr().err
    assert docker.compose_verbs() == []
    assert elsewhere.stat().st_mode == before
    assert list(elsewhere.iterdir()) == []


def test_check_data_dirs_refuses_a_path_outside_ppe(ppe, tmp_path):
    g.check_data_dirs(ppe, (ppe / "data",))
    with pytest.raises(g.GuardError, match="resolves outside ppe/"):
        g.check_data_dirs(ppe, (tmp_path / "other",))


def test_capture_is_opened_up_only_after_the_check(isolated, good, monkeypatch):
    bad = change(good, lambda c: c[S]["dbg-a"].update(privileged=True))
    monkeypatch.setattr(g, "run", FakeDocker(bad))
    assert g.main(["up", "--ci"]) == 1
    if os.name != "nt":
        assert (isolated / "data" / "capture").stat().st_mode & 0o777 != 0o777


def test_up_refuses_a_remote_endpoint_before_rendering(isolated, good, monkeypatch, capsys):
    docker = FakeDocker(good, context="tcp://192.0.2.1:2376")
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert docker.compose_verbs() == []
    assert "is not the local socket" in capsys.readouterr().err


def test_up_without_ci_on_an_undesignated_host(isolated, good, monkeypatch, capsys):
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up"]) == 1
    assert docker.calls == []
    assert "local runs need .allowed-host" in capsys.readouterr().err


def test_down_and_purge(isolated, good, monkeypatch):
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    (isolated / "data" / "ollama").mkdir()
    assert g.main(["down", "--ci"]) == 0
    assert (isolated / "data").exists()
    assert g.main(["purge", "--ci"]) == 0
    assert docker.compose_verbs() == ["config", "down", "config", "down"]
    # Then the checks for volumes left, for the state volume and for marks (#250 F3, F30).
    assert "--volumes" in docker.calls[-4]
    for c in docker.calls:
        if c[6:7] == ("down",):
            f = Path(c[c.index("-f") + 1])
            assert f.name == "effective-compose.json"
            assert not f.parent.exists()
    assert not (isolated / "data").exists()
    assert g.main(["purge", "--ci"]) == 0  # nothing left to delete is fine


@pytest.mark.parametrize("command", ["down", "purge"])
def test_down_and_purge_check_where_they_run(isolated, good, monkeypatch, capsys, command):
    """#28 item 5: down and purge refuse an undesignated host, and --ci outside Actions."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main([command]) == 1
    assert "local runs need .allowed-host" in capsys.readouterr().err
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert g.main([command, "--ci"]) == 1
    assert "--ci is accepted only when GITHUB_ACTIONS=true" in capsys.readouterr().err
    assert docker.calls == []
    assert (isolated / "data").exists()
    (isolated / ".allowed-host").write_text(g.socket.gethostname())
    assert g.main([command]) == 0
    assert docker.compose_verbs() == ["config", "down"]


@pytest.mark.parametrize("command", ["up", "down", "purge"])
@pytest.mark.parametrize(
    ("kind", "key", "name"), [("volumes", "cache", "other_data"), ("networks", "default", "x")]
)
def test_a_name_outside_the_namespace_stops_every_command(
    isolated, good, monkeypatch, capsys, command, kind, key, name
):
    """#250 F27-A: up, down and purge refuse before any Compose mutation, so neither
    `up` reuses nor `down --volumes` deletes another project's volume or network."""
    good[kind][key] = {"name": name}
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    (isolated / "data" / "ollama").mkdir()
    assert g.main([command, "--ci"]) == 1
    assert docker.compose_verbs() == ["config"]
    assert f"its name {name} is outside the project's own" in capsys.readouterr().err
    assert (isolated / "data" / "ollama").exists()


def test_purge_explains_root_owned_files(isolated, good, monkeypatch, capsys):
    monkeypatch.setattr(g, "run", FakeDocker(good))

    rmtree = g.shutil.rmtree

    def denied(path, **kwargs):
        if Path(path) != isolated / "data":  # down's private temporary directory
            return rmtree(path, **kwargs)
        raise PermissionError(path)

    monkeypatch.setattr(g.shutil, "rmtree", denied)
    assert g.main(["purge", "--ci"]) == 1
    assert "sudo rm -rf" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv", [[], ["up", "--local"], ["down", "--local"], ["up", "--ci", "--ci"], ["start"]]
)
def test_usage(argv, capsys):
    assert g.main(argv) == 2
    assert "ppe/ppe up [--ci]" in capsys.readouterr().err


def test_run_reports_a_failed_command():
    with pytest.raises(g.GuardError, match="exited 3"):
        g.run(sys.executable, "-c", "import sys; sys.exit(3)")
    assert g.run(sys.executable, "-c", "print('ok')", capture=True).strip() == "ok"


def test_run_gives_its_input_on_standard_input():
    """#284 F13: the first-init run's environment goes on standard input."""
    echo = (sys.executable, "-c", "import sys; print(sys.stdin.read()[::-1])")
    assert g.run(*echo, capture=True, input="abc").strip() == "cba"


@pytest.mark.parametrize("condition", ["service_started", None])
def test_node_a_may_wait_for_a_service_started(good, ppe, condition):
    """#284 F15, F16: a started dependency, the one condition `start --wait` keeps, passes."""
    how = {"condition": condition} if condition else None
    good["services"]["node-a"]["depends_on"] = {"ollama-a": how}
    assert not g.refusals(good, ppe)


def test_wait_for_ollama_times_out(monkeypatch):
    monkeypatch.setattr(g, "OLLAMA_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    with pytest.raises(g.GuardError, match="did not answer"):
        g.wait_for_ollama(timeout=0)


class _Version(io.BytesIO):
    def __init__(self, now, at):
        super().__init__(b'{"version": "0.40.16"}')
        self._now, self._at = now, at

    def read(self, *args):
        self._now[0] = self._at  # the body finishes at `at`, after the response opened
        return super().read(*args)


@pytest.mark.parametrize("at, late", [(120, False), (123, True)])
def test_wait_for_ollama_answer_past_the_wait_is_late(monkeypatch, at, late):
    """#298: with the wait ending at 120 s, a version request opened at 119 s whose body
    finishes at 123 s is late, as a late ready answer from node-a's container is; one at
    120 s is in time. The clock moves only while the body is read, so the wait must read it
    after the body, not just after the response opens (#305 F6)."""
    now = [119]
    monkeypatch.setattr(g.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(g.time, "sleep", lambda s: pytest.fail("no second request"))
    monkeypatch.setattr(g.urllib.request, "urlopen", lambda url, timeout: _Version(now, at))
    if late:
        with pytest.raises(g.GuardError, match=r"did not answer on .* within 1s$"):
            g.wait_for_ollama(timeout=1)
    else:
        assert g.wait_for_ollama(timeout=1) == "0.40.16"


def test_up_writes_new_keys_and_node_a_s_config(isolated, good, monkeypatch):
    """TD-slice-4a §6 (S4a-R16): an infer and an admin key in keys.json (0600), and their
    tables, digests only, after ppe/node.toml's own settings in data/config/node.toml."""
    monkeypatch.setattr(g, "run", FakeDocker(good))
    assert g.main(["up", "--ci"]) == 0
    data = isolated / "data"
    keys, config = written_keys(data)
    assert set(keys) == {"infer", "admin"}
    assert all(KEY_RE.fullmatch(k) for k in keys.values()) and keys["infer"] != keys["admin"]
    text = (data / "config" / "node.toml").read_text(encoding="utf-8")
    assert text.startswith(NODE_TOML)
    assert config["num_ctx_limits"] == [{"pattern": "qwen2.5:0.5b", "max": 32768}]
    assert config["keys"] == [
        {
            "id": f"ppe-{scope}",
            "scope": scope,
            "sha256": hashlib.sha256(keys[scope].encode("ascii")).hexdigest(),
        }
        for scope in ("infer", "admin")
    ]
    assert not any(k in text for k in keys.values())  # the digests only, never a key
    assert sorted(p.name for p in (data / "config").iterdir()) == ["node.toml"]  # no temp left
    if os.name != "nt":
        assert (data / "keys.json").stat().st_mode & 0o777 == 0o600
        assert (data / "config" / "node.toml").stat().st_mode & 0o777 == 0o644


def test_each_up_makes_new_keys(isolated, good, monkeypatch):
    monkeypatch.setattr(g, "run", FakeDocker(good))
    assert g.main(["up", "--ci"]) == 0
    first, _ = written_keys(isolated / "data")
    assert g.main(["up", "--ci"]) == 0
    second, config = written_keys(isolated / "data")
    assert set(first.values()).isdisjoint(second.values())
    assert len(config["keys"]) == 2  # replaced, not appended to


def test_node_a_s_config_exists_key_less_when_the_configuration_is_rendered(
    isolated, good, monkeypatch
):
    """So its bind source resolves to a real file; the keys come only after the guard."""
    docker = FakeDocker(good)
    seen = []

    def run(*cmd, capture=False, until=None, input=None):
        if "config" in cmd:
            path = isolated / "data" / "config" / "node.toml"
            seen.append((path.is_file(), path.read_text(encoding="utf-8")))
            assert not (isolated / "data" / "keys.json").exists()
        return docker(*cmd, capture=capture, until=until, input=input)

    monkeypatch.setattr(g, "run", run)
    assert g.main(["up", "--ci"]) == 0
    assert seen == [(True, NODE_TOML)]
    written_keys(isolated / "data")


def test_a_refused_up_leaves_the_running_ppe_s_keys_as_they_were(isolated, good, monkeypatch):
    """A second `up` that the guard refuses changes neither keys.json nor node-a's config, so
    a PPE still running keeps answering the keys the tests read."""
    monkeypatch.setattr(g, "run", FakeDocker(good))
    assert g.main(["up", "--ci"]) == 0
    data = isolated / "data"
    before = [(data / f).read_bytes() for f in ("keys.json", "config/node.toml")]
    bad = change(good, lambda c: c[S]["dbg-a"].update(privileged=True))
    monkeypatch.setattr(g, "run", FakeDocker(bad))
    assert g.main(["up", "--ci"]) == 1
    assert [(data / f).read_bytes() for f in ("keys.json", "config/node.toml")] == before


def test_a_symlink_where_a_key_file_goes_is_replaced_not_followed(isolated, good, monkeypatch):
    data = isolated / "data"
    (data / "config").mkdir()
    target = isolated.parent / "elsewhere.txt"
    target.write_text("untouched", encoding="utf-8")
    try:
        (data / "keys.json").symlink_to(target)
        (data / "config" / "node.toml").symlink_to(target)
    except OSError:
        pytest.skip("symlinks need privileges on this platform")
    monkeypatch.setattr(g, "run", FakeDocker(good))
    assert g.main(["up", "--ci"]) == 0
    assert target.read_text(encoding="utf-8") == "untouched"
    assert not (data / "keys.json").is_symlink()
    assert not (data / "config" / "node.toml").is_symlink()
    written_keys(data)


def test_a_check_unchanged_refusal_leaves_the_running_ppe_s_keys_as_they_were(
    isolated, good, monkeypatch, capsys
):
    """The keys are written after the hash check, so its refusal changes neither file."""
    monkeypatch.setattr(g, "run", FakeDocker(good))
    assert g.main(["up", "--ci"]) == 0
    data = isolated / "data"
    before = [(data / f).read_bytes() for f in ("keys.json", "config/node.toml")]
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    write = g.write_checked

    def tampered(config):
        path, digest = write(config)
        path.write_text(json.dumps({**config, "x": 1}))
        return path, digest

    monkeypatch.setattr(g, "write_checked", tampered)
    assert g.main(["up", "--ci"]) == 1
    assert "changed after the guard checked it" in capsys.readouterr().err
    assert docker.compose_verbs() == ["config"]
    assert [(data / f).read_bytes() for f in ("keys.json", "config/node.toml")] == before


def test_a_failed_first_key_write_leaves_no_temporary_file(isolated, monkeypatch):
    """node.toml is written first; its failure writes nothing and leaves no temporary file."""
    (isolated / "data" / "config").mkdir(parents=True)

    def fail(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(g.os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        g.write_keys(isolated, isolated / "data")
    assert list((isolated / "data" / "config").iterdir()) == []
    assert list((isolated / "data").glob(".keys.json.*")) == []
    assert not (isolated / "data" / "keys.json").exists()


def test_a_failed_keys_json_write_leaves_the_old_keys_json(isolated, good, monkeypatch):
    """A failure on the second replace (keys.json) leaves the old keys.json, which the running
    node-a's keys still match, and no temporary file."""
    monkeypatch.setattr(g, "run", FakeDocker(good))
    assert g.main(["up", "--ci"]) == 0
    data = isolated / "data"
    old_keys = (data / "keys.json").read_bytes()
    old_toml = (data / "config" / "node.toml").read_bytes()
    replace = os.replace
    calls = []

    def fail_second(src, dst):
        calls.append(Path(dst).name)
        if len(calls) == 2:
            raise OSError("disk full")
        replace(src, dst)

    monkeypatch.setattr(g.os, "replace", fail_second)
    with pytest.raises(OSError, match="disk full"):
        g.write_keys(isolated, data)
    assert calls == ["node.toml", "keys.json"]
    assert (data / "keys.json").read_bytes() == old_keys
    assert (data / "config" / "node.toml").read_bytes() != old_toml  # replaced first
    assert sorted(p.name for p in data.iterdir()) == [
        "capture",
        "config",
        "keys.json",
        "metrics",
        "ollama",
    ]
    assert sorted(p.name for p in (data / "config").iterdir()) == ["node.toml"]


def test_up_refuses_a_file_where_the_config_directory_goes(isolated, good, monkeypatch, capsys):
    """A regular file at data/config is a refusal naming it, not a traceback from lstat."""
    (isolated / "data").mkdir(exist_ok=True)
    (isolated / "data" / "config").write_text("", encoding="utf-8")
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert (
        f"{isolated / 'data' / 'config'} exists but is not a directory" in capsys.readouterr().err
    )
    assert docker.compose_verbs() == []


@pytest.mark.parametrize("which", ["data/keys.json", "data/config/node.toml"])
def test_up_refuses_a_key_file_path_that_is_a_directory(isolated, good, monkeypatch, capsys, which):
    """Docker makes a directory at a missing bind source; `up` refuses it before writing."""
    (isolated / which).mkdir(parents=True)
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    assert f"{isolated / which} exists but is neither a regular file nor a symlink" in (
        capsys.readouterr().err
    )
    assert docker.compose_verbs() == []
    data = isolated / "data"
    assert not (data / "ollama").exists() and not (data / "capture").exists()
    assert not (data / "keys.json").is_file()
    assert not (data / "config" / "node.toml").is_file()


def test_the_committed_compose_file_uses_only_allowed_keys():
    """Without Docker: every service key in the real compose.yaml is on the allowlist."""
    compose = yaml.safe_load((ROOT / "ppe/compose.yaml").read_text(encoding="utf-8"))
    assert set(compose) <= {"name", "services", "volumes"}
    assert compose["volumes"] == {g.STATE_VOLUME: {}}  # local, not external (TD-slice-4c §9)
    for name, service in compose["services"].items():
        assert set(service) <= g.SERVICE_KEYS, name
        assert set(service["deploy"]) <= g.DEPLOY_KEYS, name
        assert set(service["deploy"]["resources"]) <= g.RESOURCE_KEYS, name
        assert set(service["deploy"]["resources"]["limits"]) <= g.LIMIT_KEYS, name


def test_the_committed_compose_file_passes_the_guard():
    """The real compose.yaml, rendered by Docker Compose, passes (skipped without Docker)."""
    if not shutil.which("docker"):
        pytest.skip("docker is not installed")
    r = subprocess.run(
        ["docker", "compose", "-f", str(ROOT / "ppe/compose.yaml"), "config", "--format", "json"],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        pytest.skip(f"docker compose is unavailable: {r.stderr.strip()[:200]}")
    config = g.resolve_binds(json.loads(r.stdout))
    assert g.refusals(config, ROOT / "ppe") == []
    assert set(config["services"]) == {"ollama-a", "cap-a", "dbg-a", "node-a"}
    env = config["services"]["ollama-a"]["environment"]
    assert env == {
        "OLLAMA_HOST": "127.0.0.1:11435",
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_CONTEXT_LENGTH": "2048",
    }
    assert "tcp dst port 11435" in config["services"]["cap-a"]["command"]
    # The sidecar (TD-slice-1 §6, S1-14): in Ollama's namespace, with no capability, its lock
    # directory on a tmpfs, its code mounted read-only from ppe/data/node. From S4a-5 it runs
    # as a node runs (TD-slice-4a §6, S4a-R16): not in test mode, with keys, listening on every
    # address of the namespace at the port ollama-a publishes; there is no forwarder.
    node = config["services"]["node-a"]
    assert node["network_mode"] == "service:ollama-a"
    assert node["cap_drop"] == ["ALL"] and not node.get("cap_add")
    node_env = node["environment"]
    assert node_env["SERIATIM_NODE_LISTEN_HOST"] == ANY_ADDRESS
    assert node_env["SERIATIM_NODE_LISTEN_PORT"] == "11436"
    assert "SERIATIM_NODE_ALLOW_UNAUTHENTICATED" not in node_env
    assert not any(k.startswith("SERIATIM_NODE_KEYS") for k in node_env)  # the file only
    assert node_env["SERIATIM_NODE_OLLAMA_URL"] == "http://127.0.0.1:11435"
    assert node_env["SERIATIM_NODE_LOCK_DIR"] == "/run/seriatim"
    assert node_env["SERIATIM_NODE_DRAIN_S"] == "10"
    mounts = {m["target"]: m for m in node["volumes"]}
    # The lock directory's tmpfs is the `tmpfs` key, which the first-init run need not copy
    # (#284); no tmpfs is a `volumes` entry.
    assert node["tmpfs"] == ["/run/seriatim"]
    assert node_env["SERIATIM_NODE_METRICS_TEXTFILE_DIR"] == "/var/lib/seriatim-metrics"
    assert all(m["type"] != "tmpfs" for m in node["volumes"])
    # The state directory (TD-slice-4c §9): Linux's default, on the named volume, apart from
    # the tmpfs lock directory; no SERIATIM_NODE_STATE_DIR, which is test mode only.
    assert mounts["/var/lib/seriatim"]["type"] == "volume"
    assert mounts["/var/lib/seriatim"]["source"] == g.STATE_VOLUME
    assert "SERIATIM_NODE_STATE_DIR" not in node_env
    assert mounts["/opt/seriatim"]["read_only"] is True
    assert mounts["/opt/seriatim"]["source"] == os.path.realpath(ROOT / "ppe/data/node")
    # Its keys and num_ctx limits (TD-slice-3 §6, Q13; TD-slice-4a §6): the copy of
    # ppe/node.toml that `ppe/ppe up` writes with the keys' tables, read-only, named by the
    # config variable; neither is ever in the environment (SPEC REQ-23).
    config_file = "/opt/seriatim-config/node.toml"
    assert node_env["SERIATIM_NODE_CONFIG"] == config_file
    assert "SERIATIM_NODE_NUM_CTX_LIMITS" not in node_env
    assert mounts[config_file]["type"] == "bind" and mounts[config_file]["read_only"] is True
    assert mounts[config_file]["source"] == os.path.realpath(ROOT / "ppe/data/config/node.toml")
    # The metrics directory is a host directory a collector can read (SPEC REQ-67), writable.
    metrics = mounts["/var/lib/seriatim-metrics"]
    assert metrics["type"] == "bind" and not metrics.get("read_only")
    assert metrics["source"] == os.path.realpath(ROOT / "ppe/data/metrics/textfile")
    published = {
        (p["host_ip"], int(p["published"]), p["target"])
        for p in config["services"]["ollama-a"]["ports"]
    }
    assert published == {("127.0.0.1", 11434, 11434), ("127.0.0.1", 11436, 11436)}


CONFLICT = "docker: Error response from daemon: Conflict. The container name is already in use"


class FakeLock:
    """The lock container: ours (`mine`), another's (`other`), or free; `slow` to remove."""

    def __init__(self):
        self.mine = self.other = self.slow = False
        self.takes = 0
        self.untils: list[float] = []  # each attempt's limit, a monotonic time (#282)

    def take(self, image, until):
        self.untils.append(until)
        assert image == PIN  # resolved once, before the wait
        self.takes += 1
        if self.mine or self.other:
            return CONFLICT
        self.mine = True
        lock = self

        class Stdin:
            def close(self):
                lock.mine = False

        def wait(timeout):
            if lock.slow:
                raise subprocess.TimeoutExpired("docker", timeout)
            return 0

        return types.SimpleNamespace(
            stdin=Stdin(), wait=wait, poll=lambda: None if lock.mine else 0
        )


@pytest.fixture
def daemon_lock(monkeypatch):
    lock = FakeLock()
    monkeypatch.setattr(g, "_take_lock", lock.take)
    monkeypatch.setattr(g, "lock_image", lambda: PIN)
    monkeypatch.setattr(g, "LOCK_POLL", 0.02)
    return lock


@pytest.mark.parametrize(
    ("command", "at"),
    [
        ("purge", ("docker", "volume", "ls", "--format")),
        ("purge", ("docker", "volume", "rm", "--force")),
        ("up", ("docker", "volume", "create")),
        ("up", ("docker", "run")),  # the first init
        ("down", ("docker", "compose", "-p")),  # every Compose call
    ],
)
def test_one_ppe_command_at_a_time_on_a_daemon(
    isolated, good, daemon_lock, monkeypatch, command, at
):
    """#250 F35: `up`, `down` and `purge` hold the daemon's lock at each of these steps."""
    docker = FakeDocker(good)
    docker.marks.add(g.PENDING_MARK + "1" * 16)
    seen = []

    def watching(*cmd, capture=False, until=None, input=None):
        if cmd[: len(at)] == at:
            seen.append(daemon_lock.mine)
        return docker(*cmd, capture=capture, until=until, input=input)

    monkeypatch.setattr(g, "run", watching)
    assert g.main([command, "--ci"]) == 0
    assert seen and all(seen)
    assert not daemon_lock.mine  # released once the command is done


@pytest.mark.parametrize("when", ["before", "after", "volume"])
def test_a_purge_that_loses_its_lock_keeps_a_new_up_s_mark_and_the_data(
    isolated, good, daemon_lock, monkeypatch, capsys, when
):
    """#250 F42: the lock lost, and another `up`'s mark made (`before` or `after` the listing),
    maybe with its `volume`: the purge fails, removing neither the mark nor ppe/data/."""
    docker = FakeDocker(good)
    new = g.PENDING_MARK + "9" * 16

    def losing(*cmd, capture=False):
        listing = cmd[:3] == ("docker", "volume", "ls") and "--filter" in cmd
        if listing and when != "before":
            out = docker(*cmd, capture=capture)
        if listing:
            daemon_lock.mine, daemon_lock.other = False, True
            docker.marks.add(new)
            if when == "volume":
                docker.volumes.add(g.STATE_NAME)
        return out if listing and when != "before" else docker(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", losing)
    assert g.main(["purge", "--ci"]) == 1
    assert "ended during this command" in capsys.readouterr().err
    assert new in docker.marks and (isolated / "data").is_dir()


def test_a_command_waits_for_the_lock(isolated, good, daemon_lock, monkeypatch, capsys):
    """#250 F35: a purge waits for another command's lock, running nothing on Docker till then."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    daemon_lock.other = True
    result = []

    def run_purge():
        result.append(g.main(["purge", "--ci"]))

    worker = threading.Thread(target=run_purge, daemon=True)
    try:
        worker.start()
        worker.join(timeout=1)
        assert worker.is_alive()
        assert "down" not in docker.compose_verbs()
    finally:
        daemon_lock.other = False
    worker.join(timeout=30)
    assert result == [0]
    assert "down" in docker.compose_verbs()
    assert "ppe: waiting for another ppe command" in capsys.readouterr().err


def test_a_lock_held_past_lock_wait_stops_the_command(
    isolated, good, daemon_lock, monkeypatch, capsys
):
    """#250 F39: a held lock cannot stall a command forever; it stops, saying why."""
    docker = FakeDocker(good)
    given, take = [], daemon_lock.take

    def timed(image, until):
        given.append(until - time.monotonic())
        return take(image, until)

    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g, "_take_lock", timed)
    monkeypatch.setattr(g, "LOCK_WAIT", 0.3)
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 1
    assert "has held this daemon's PPE lock (seriatim-ppe-lock)" in capsys.readouterr().err
    assert docker.compose_verbs() == []
    # #250 F46: each attempt gets the wait left, but at least LOCK_STALE
    assert given and all(g.LOCK_STALE - 1 < t <= g.LOCK_STALE for t in given)


def test_a_lock_container_that_never_started_stops_the_command(
    isolated, good, daemon_lock, monkeypatch, capsys
):
    """A start cut short: stop once it has sat created for LOCK_STALE, naming it. A running
    or removing holder restarts the count."""
    docker = FakeDocker(good)
    states = iter(["created", "running", "created", "removing", "created", "created"])
    looks = []

    def watching(*cmd, capture=False, until=None, input=None):
        if cmd[:3] == ("docker", "container", "inspect"):
            looks.append(until)
            ticks[0] += 1  # the look takes a tick: 4 a turn, as each turn reads the clock 3 times
            return next(states, "created") + "\n"
        return docker(*cmd, capture=capture)

    ticks = [-1]

    def clock():
        ticks[0] += 1
        return float(ticks[0])

    monkeypatch.setattr(g.time, "monotonic", clock)
    monkeypatch.setattr(g, "LOCK_STALE", 6.0)
    monkeypatch.setattr(g, "run", watching)
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 1
    assert "docker rm seriatim-ppe-lock" in capsys.readouterr().err
    assert daemon_lock.takes == 7
    # #250 F46: each attempt and each look is bounded by the wait left
    assert daemon_lock.untils == [g.LOCK_WAIT] * 7  # the deadline, read at 0
    assert looks == [g.LOCK_WAIT] * 7  # #287 F3: the deadline itself, launch included
    assert docker.compose_verbs() == []


def test_a_slow_attempt_is_no_time_stuck(isolated, good, daemon_lock, monkeypatch):
    """#250 F47: a lock seen created is stale LOCK_STALE after that look ends, not after the
    start of an attempt, or a look, that took 35s."""
    docker = FakeDocker(good)
    clock, take = [0.0], daemon_lock.take

    def slow(image, until):
        clock[0] += 35 if daemon_lock.takes == 0 else 1
        return take(image, until)

    def watching(*cmd, capture=False, until=None, input=None):
        if cmd[:3] == ("docker", "container", "inspect"):
            daemon_lock.other = daemon_lock.takes < 2  # free at the third
            clock[0] += 35 if daemon_lock.takes == 1 else 0
            return "created\n"
        return docker(*cmd, capture=capture)

    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g, "_take_lock", slow)
    monkeypatch.setattr(g, "run", watching)
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 0
    assert daemon_lock.takes == 3 and "down" in docker.compose_verbs()


def test_no_look_follows_an_attempt_past_the_wait(isolated, good, daemon_lock, monkeypatch, capsys):
    clock = iter(range(1000))
    monkeypatch.setattr(g.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(g, "LOCK_WAIT", 1.5)
    monkeypatch.setattr(g, "run", docker := FakeDocker(good))
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 1
    assert "has held this daemon's PPE lock" in capsys.readouterr().err
    assert ("docker", "container", "inspect") not in {c[:3] for c in docker.calls}


@pytest.mark.parametrize("returns_at", [929.0, 900.0, 899.5])
def test_no_attempt_follows_a_look_or_poll_that_ends_past_the_wait(
    isolated, good, daemon_lock, monkeypatch, capsys, returns_at
):
    """#282: a look that returns at or past the deadline (929 or 900 against 900), or one
    whose poll sleep ends there (899.5 + 0.5), starts no other attempt: the command stops."""
    docker = FakeDocker(good)
    clock = [0.0]

    def watching(*cmd, capture=False, until=None, input=None):
        if cmd[:3] == ("docker", "container", "inspect"):
            clock[0] = returns_at
            daemon_lock.other = False  # an attempt now would get the lock
            return "running\n"
        return docker(*cmd, capture=capture)

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.time, "sleep", sleep)
    monkeypatch.setattr(g, "LOCK_WAIT", 900.0)
    monkeypatch.setattr(g, "LOCK_POLL", 1.0)
    monkeypatch.setattr(g, "run", watching)
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 1
    assert "has held this daemon's PPE lock" in capsys.readouterr().err
    assert daemon_lock.takes == 1 and docker.compose_verbs() == []
    assert clock[0] == max(returns_at, 900.0)  # stopped where the look or the poll ended


def test_a_look_is_timed_from_the_reading_that_cleared_it(
    isolated, good, daemon_lock, monkeypatch, capsys
):
    """#287 F1: a refused attempt, then a check at 899.99 and the clock at 900 by the look:
    the look is timed from 899.99, the reading checked, with no later read before it starts;
    then the next turn, at 900, stops."""
    docker = FakeDocker(good)
    readings = iter([0.0, 1.0, 899.99, 900.0, 900.0])
    last = [None]

    def clock():
        last[0] = next(readings)
        return last[0]

    looks = []

    def watching(*cmd, capture=False, until=None, input=None):
        if cmd[:3] == ("docker", "container", "inspect"):
            looks.append((last[0], until))
            return "running\n"
        return docker(*cmd, capture=capture)

    monkeypatch.setattr(g.time, "monotonic", clock)
    monkeypatch.setattr(g.time, "sleep", lambda _: None)
    monkeypatch.setattr(g, "LOCK_WAIT", 900.0)
    monkeypatch.setattr(g, "run", watching)
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 1
    assert "has held this daemon's PPE lock" in capsys.readouterr().err
    assert looks == [(899.99, 899.99 + g.LOCK_STALE)]  # from the checked reading, the floor
    assert daemon_lock.takes == 1 and docker.compose_verbs() == []


class LateHeldPopen:
    """A `docker run` client whose launch takes `launch` seconds and whose `held` comes
    `ack` seconds into the read, on a fake clock (#287 F2)."""

    def __init__(self, clock, launch, ack, stuck=False):
        self.clock, self.launch, self.ack, self.stuck = clock, launch, ack, stuck
        self.waits: list[float] = []
        self.killed = False
        self.stdin_closed_at_kill: bool | None = None
        self.events: list[str] = []  # the order of the closes and the kill

    def __call__(self, argv, **kw):
        self.clock[0] += self.launch
        popen = self

        class Stream:
            closed = False

            def readline(self, size):
                popen.clock[0] += popen.ack
                return "held\n"

            def read(self, size):
                return ""

            def close(self):
                self.closed = True
                popen.events.append("close")

        class Err(Stream):
            def readline(self, size):  # stderr is read by line (#291): nothing on it
                return ""

        self.stdin, self.stdout, self.stderr = Stream(), Stream(), Err()
        return self

    def poll(self):  # running until its stdin ends, or, if `stuck`, until killed
        return None if not self.killed and (self.stuck or not self.stdin.closed) else 0

    def kill(self):
        assert self.stuck, "a client that has exited by the poll is not killed"
        self.killed, self.killed_at = True, self.clock[0]
        self.stdin_closed_at_kill = self.stdin.closed
        self.events.append("kill")

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.stuck and not self.killed:
            self.clock[0] += timeout  # a wait before the kill spends the clock (#287 F5)
            raise subprocess.TimeoutExpired("docker", timeout)


LET_GO = "its container seriatim-ppe-lock took it after the wait for it, so it was let go"


@pytest.mark.parametrize(
    ("ack", "stuck", "held"), [(29.5, False, True), (29.75, False, False), (29.75, True, False)]
)
def test_a_lock_held_after_its_limit_is_let_go(monkeypatch, ack, stuck, held):
    """#287 F2: an attempt at 899.5 with its limit at 930, a 1s launch, then `held` `ack`s
    into the read: at 930.0 it holds the lock; at 930.25, too late, it is let go (its stdin
    closed, so the container goes) and the attempt fails. A client `stuck` then is killed
    at once, at 930.25, with no wait before the kill (#287 F5); the reap comes after it."""
    clock = [899.5]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", popen := LateHeldPopen(clock, 1.0, ack, stuck))
    got = g._take_lock(PIN, 930.0)
    if held:
        assert got is popen and not popen.stdin.closed and popen.waits == []
    else:
        assert got == LET_GO
        assert popen.stdin.closed and popen.stdout.closed and popen.stderr.closed
        assert (popen.waits, popen.killed) == ([30] if stuck else [], stuck)
        # stdin is released before any kill; the readers close their own pipes (#288 F16)
        # (stdin's release, its close in the cleanup, and each reader's own), and one kill
        assert sorted(popen.events) == ["close"] * 4 + (["kill"] if stuck else [])
        assert popen.stdin_closed_at_kill is (True if stuck else None)
        if stuck:
            assert popen.killed_at == 930.25


def test_a_slow_launch_leaves_a_silent_client_no_extra_wait(monkeypatch):
    """#287 F2: the read waits only for the time left after the launch: a launch that ends
    past the limit leaves none, so a silent client is killed at once, not a wait later."""
    clock, silent = [899.5], SilentPopen()

    def launch(argv, **kw):
        clock[0] += 31.0  # past the 930 limit
        return silent(argv, **kw)

    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", launch)
    start = time.perf_counter()
    assert g._take_lock(PIN, 930.0) == (
        "its container seriatim-ppe-lock did not start within the wait for it"
    )
    assert time.perf_counter() - start < 5 and silent.killed.is_set()


def test_a_late_held_lock_runs_no_command(isolated, good, monkeypatch, capsys):
    """#287 F2, end to end: the one attempt (limit 30s on, the wait being 0.1s) launches in 1s
    and says `held` 29.75s later: the command fails, running nothing on Docker."""
    docker = FakeDocker(good)
    clock = [0.0]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g, "_take_lock", TAKE_LOCK)
    monkeypatch.setattr(g, "LOCK_WAIT", 0.1)
    monkeypatch.setattr(g.subprocess, "Popen", popen := LateHeldPopen(clock, 1.0, 29.75))
    assert g.main(["down", "--ci"]) == 1
    assert f"cannot take the PPE lock: {LET_GO}" in capsys.readouterr().err
    assert popen.stdin.closed and docker.compose_verbs() == [] and not g._held


class StalledPopen:
    """A client on a fake clock: its launch takes `launch` seconds; it prints `first` (or
    nothing, EOF) and then stalls until killed (#287 F3, F4)."""

    def __init__(self, clock, launch, first="", at=None, err=""):
        self.clock, self.launch, self.first, self.at, self.err = clock, launch, first, at, err
        self.reads: list[float] = []  # each communicate's timeout
        self.killed_at: float | None = None

    def __call__(self, argv, **kw):
        self.clock[0] += self.launch
        popen = self

        class Stream:
            def readline(self, size=-1):
                if popen.at is not None:
                    popen.clock[0] = popen.at  # the line, or EOF, comes then
                return popen.first

            def read(self, size):
                return ""

            def close(self):
                pass

        class Err(Stream):
            def __init__(self):
                self.left = popen.err

            def readline(self, size=-1):  # stderr is read by line (#291)
                out, self.left = self.left, ""
                return out

        self.stdout, self.stdin, self.stderr = Stream(), None, Err()
        return self

    def poll(self):  # stalled until killed
        return None if self.killed_at is None else -9

    def kill(self):
        self.killed_at = self.clock[0]

    def wait(self, timeout):
        self.reads.append(timeout)
        if self.killed_at is None:
            self.clock[0] += timeout
            raise subprocess.TimeoutExpired("docker", timeout)
        return -9

    def communicate(self, timeout):
        self.wait(timeout)
        return "", self.err

    @property
    def returncode(self):
        return -9


def test_a_stalled_look_after_a_slow_launch_is_killed_by_its_limit(monkeypatch):
    """#287 F3: a look at 899.99 with its limit at 929.99, a 1s launch, then a stalled
    client: it is killed at 929.99, not 30s after the launch, and reaped after the kill."""
    clock = [899.99]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", popen := StalledPopen(clock, 1.0))
    assert g._lock_state(929.99) == ""
    assert popen.killed_at == pytest.approx(929.99) and popen.killed_at <= 929.99 + 1e-9
    assert popen.reads == [pytest.approx(29.0), 30]  # the time left after launch, the reap


def test_run_until_returns_a_quick_calls_output():
    """#287 F3: `until` far off: a call that ends in time gives its output, or its error."""
    far = time.monotonic() + 30
    assert g.run(sys.executable, "-c", "print('ok')", capture=True, until=far).strip() == "ok"
    with pytest.raises(g.GuardError, match="exited 3: no"):
        code = "import sys; sys.stderr.write('no'); sys.exit(3)"
        g.run(sys.executable, "-c", code, capture=True, until=far)


def test_a_real_call_past_until_is_killed_and_stops():
    """#287 F3: a stalled call is killed at `until`, a monotonic time."""
    start = time.monotonic()
    with pytest.raises(g.GuardError, match="ran past its limit"):
        g.run(sys.executable, "-c", "import time; time.sleep(30)", until=start + 0.2)
    assert time.monotonic() - start < 10


@pytest.mark.parametrize("first", ["", "Unable to find image\n"])
def test_a_stalled_attempt_after_another_line_is_killed_by_its_limit(monkeypatch, first):
    """#287 F4: an attempt at 899.99 with its limit at 929.99, whose client gives EOF or a
    line other than `held` at 929.90 and then stalls, is killed at 929.99: the error read
    gets only the 0.09s left, with no floor, and the reap comes after the kill."""
    clock = [899.99]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", popen := StalledPopen(clock, 0.0, first, 929.90))
    got = g._take_lock(PIN, 929.99)
    assert got == "its container seriatim-ppe-lock did not start within the wait for it"
    assert popen.killed_at == pytest.approx(929.99) and popen.killed_at <= 929.99 + 1e-9
    assert popen.reads == [pytest.approx(0.09), 30]


def test_a_call_interrupted_before_its_limit_is_killed(monkeypatch):
    """#287 self-review: Ctrl-C during a bounded call ends the call too, then goes on up."""
    popen = StalledPopen([0.0], 0.0)

    def interrupted(timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(popen, "communicate", interrupted)
    monkeypatch.setattr(g.subprocess, "Popen", popen)
    with pytest.raises(KeyboardInterrupt):
        g.run("docker", "container", "inspect", capture=True, until=time.monotonic() + 30)
    assert popen.killed_at is not None


def test_dockers_error_at_the_limit_is_kept(monkeypatch):
    """#287 self-review: EOF just at the limit leaves a read of 0, which times out even for
    a client that has exited; its error, read in the reap after the kill, is still given."""
    clock = [899.99]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    popen = StalledPopen(clock, 0.0, "", 929.99, CONFLICT + "\n")
    monkeypatch.setattr(g.subprocess, "Popen", popen)
    assert g._take_lock(PIN, 929.99) == CONFLICT
    assert popen.reads == [0, 30]


def test_a_lock_container_gone_at_each_look_is_waited_for(
    isolated, good, daemon_lock, monkeypatch, capsys
):
    """Gone between the conflict and the look: a holder that let go, so wait on."""
    docker = FakeDocker(good)

    def watching(*cmd, capture=False, until=None, input=None):
        if cmd[:3] == ("docker", "container", "inspect"):
            raise g.GuardError("docker container inspect ... exited 1")
        return docker(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", watching)
    monkeypatch.setattr(g, "LOCK_STALE", 0.0)
    monkeypatch.setattr(g, "LOCK_WAIT", 0.2)
    daemon_lock.other = True
    assert g.main(["down", "--ci"]) == 1
    assert "has held this daemon's PPE lock" in capsys.readouterr().err


def test_a_lock_lost_during_a_command_fails_it(isolated, good, daemon_lock, monkeypatch, capsys):
    """Its container removed by hand meanwhile: another command may have overlapped."""
    docker = FakeDocker(good)

    def watching(*cmd, capture=False):
        if cmd[:3] == ("docker", "compose", "-p"):
            daemon_lock.mine = False  # `docker rm -f seriatim-ppe-lock`, say
        return docker(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", watching)
    assert g.main(["down", "--ci"]) == 1
    assert "ended during this command" in capsys.readouterr().err


def test_a_docker_error_taking_the_lock_stops_the_command(
    isolated, good, daemon_lock, monkeypatch, capsys
):
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g, "_take_lock", lambda *_: "docker: Cannot connect to the Docker daemon")
    assert g.main(["down", "--ci"]) == 1
    assert "cannot take the PPE lock: docker: Cannot connect" in capsys.readouterr().err
    assert docker.compose_verbs() == []


def test_the_lock_is_reentrant_and_a_slow_removal_is_no_failure(daemon_lock):
    daemon_lock.slow = True
    with g.lifecycle_lock():
        with g.lifecycle_lock():
            assert daemon_lock.mine
        assert daemon_lock.mine
    assert (daemon_lock.takes, daemon_lock.mine, g._held) == (1, False, [])


def test_a_failed_command_releases_the_lock(isolated, good, daemon_lock, monkeypatch):
    docker = FakeDocker(good)
    docker.interrupt_at = "init-state"
    monkeypatch.setattr(g, "run", docker)
    with pytest.raises(KeyboardInterrupt):
        g.main(["up", "--ci"])
    assert not daemon_lock.mine
    assert not g._held


class FakePopen:
    """`docker run` of the lock container: what it prints, and the argv it was given."""

    def __init__(self, out, err=""):
        self.out, self.err, self.argv = out, err, None

    def __call__(self, argv, **kw):
        self.argv, self.kw = argv, kw
        self.stdin, self.stdout, self.stderr = None, io.StringIO(self.out), io.StringIO(self.err)
        return self

    def poll(self):
        return getattr(self, "code", None)  # a held lock runs until its stdin ends

    def wait(self, timeout):
        assert 0 < timeout <= 5.0  # #250 F46: within the attempt's limit
        self.code = 125
        return 125


def test_the_lock_is_a_container_tied_to_this_process(monkeypatch):
    """#250 F39-F41: one LOCK_NAME container per daemon, ended only by our pipe's end."""
    popen = FakePopen("held\n")
    monkeypatch.setattr(g.subprocess, "Popen", popen)
    assert g._take_lock(PIN, time.monotonic() + 5.0) is popen
    argv = popen.argv
    assert argv[:2] == ["docker", "run"]
    assert {"-i", "--rm", "--read-only", "--quiet", "--sig-proxy=false"} <= set(argv)
    named = {argv[i]: argv[i + 1] for i in range(len(argv) - 1)}
    assert (named["--name"], named["--network"], named["--cap-drop"]) == (
        "seriatim-ppe-lock",
        "none",
        "ALL",
    )
    assert PIN in argv and "sys.stdin.read()" in argv[-1]
    assert (popen.kw["stdin"], popen.kw["start_new_session"]) == (g.subprocess.PIPE, True)


def test_a_lock_not_taken_is_dockers_error(monkeypatch):
    monkeypatch.setattr(g.subprocess, "Popen", FakePopen("", CONFLICT + "\n"))
    assert g._take_lock(PIN, time.monotonic() + 5.0) == CONFLICT


@pytest.mark.parametrize(
    ("out", "said"),
    [
        ("", ""),
        ("   \n", ""),  # a first line of whitespace alone is not quoted
        ("starting\n", ", its first line 'starting',"),
        ("  " + "x" * 250 + "  \n", f", its first line {'x' * 200!r},"),  # #293 F4
    ],
)
def test_a_lock_not_taken_with_no_error_says_why(monkeypatch, out, said):
    """#291: a client that ends without the lock and with no error read gives a reason
    naming its exit status (and up to the first 200 characters of its first line's text,
    leading and trailing whitespace stripped, if it has any), never a blank one."""
    monkeypatch.setattr(g.subprocess, "Popen", FakePopen(out, ""))
    assert g._take_lock(PIN, time.monotonic() + 5.0) == (
        f"the Docker client starting its container seriatim-ppe-lock exited 125{said} "
        "without taking it, and no error from Docker was read in time"
    )


IN_USE = "the configuration is already in use"  # a first line that reads as contention


def test_a_first_line_never_reads_as_the_lock_in_use(isolated, good, monkeypatch, capsys):
    """#293 F1: a client that fails with no error read, its first line on stdout saying
    "is already in use", stops the command at once: no look at the lock, no wait for it."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g, "_take_lock", TAKE_LOCK)
    monkeypatch.setattr(g, "LOCK_WAIT", 1.0)
    monkeypatch.setattr(g, "LOCK_STALE", 1.0)  # each attempt's limit within FakePopen's 5 s
    looks = []
    monkeypatch.setattr(g, "_lock_state", lambda until: looks.append(until) or "running")
    monkeypatch.setattr(g.subprocess, "Popen", FakePopen(IN_USE + "\n", ""))
    assert g.main(["down", "--ci"]) == 1
    err = capsys.readouterr().err
    assert (
        "cannot take the PPE lock: the Docker client starting its container "
        f"seriatim-ppe-lock exited 125, its first line {IN_USE!r}, without taking it"
    ) in err
    assert "waiting for another ppe command" not in err and looks == []
    assert docker.compose_verbs() == [] and not g._held


class HeldOpen(io.StringIO):
    """A stderr whose writer a helper process still holds: its lines, if any, and then a
    read that waits for more, or the end, and gets neither until `free` is set; `waiting`
    is set once it waits (#291)."""

    def __init__(self, lines=""):
        super().__init__(lines)
        self.free, self.waiting = threading.Event(), threading.Event()

    def readline(self, size=-1):
        if line := super().readline(size):
            return line
        self.waiting.set()
        self.free.wait(60)
        return ""


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        (CONFLICT + "\n", CONFLICT),  # read as written: the wait for the lock goes on
        (
            "",
            "the Docker client starting its container seriatim-ppe-lock exited 125, its "
            "first line 'starting', without",
        ),
    ],
)
def test_a_lock_not_taken_with_stderr_held_open(monkeypatch, lines, reason):
    """#291: the client exits, but a helper keeps its stderr open, so the reader is still
    waiting when its grace (spent at once here) ends: a line already written is still
    Docker's error, and with none the reason is still given; the reader closes the pipe
    once it ends."""
    popen, stderr = FakePopen("starting\n"), HeldOpen(lines)
    real, real_wait = popen.__call__, popen.wait

    def started(argv, **kw):
        real(argv, **kw)
        popen.stderr = stderr
        return popen

    def wait(timeout):  # it exits once its stderr reader has read what was written
        assert stderr.waiting.wait(10)
        return real_wait(timeout)

    class Spent(threading.Thread):
        def join(self, timeout=None):
            if timeout == 5:  # the grace, spent: the helper keeps the pipe open
                return
            super().join(timeout)

    monkeypatch.setattr(g.subprocess, "Popen", started)
    monkeypatch.setattr(popen, "wait", wait)
    monkeypatch.setattr(g.threading, "Thread", Spent)
    try:
        assert g._take_lock(PIN, time.monotonic() + 5.0).startswith(reason)
        assert not stderr.closed  # left to its reader
    finally:
        stderr.free.set()  # the helper ends: the reader returns and closes the pipe
    deadline = time.monotonic() + 10
    while not stderr.closed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stderr.closed


def test_a_stderr_line_is_kept_while_its_pipe_stays_open():
    """#291: on a real pipe whose writer stays open, a line of stderr is kept as soon as it
    is written; a read of LOCK_LINE characters would wait for more, or the end."""
    err_r, err_w = os.pipe()
    proc = types.SimpleNamespace(stderr=open(err_r, encoding="utf-8"))  # noqa: SIM115
    client = g._Client(proc)
    reader = threading.Thread(target=client.read_err, daemon=True)
    reader.start()
    try:
        os.write(err_w, (CONFLICT + "\n").encode())
        deadline = time.monotonic() + 10
        while not client.err and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.error() == CONFLICT and reader.is_alive()  # kept, the pipe still open
    finally:  # even on a failure above, the pipe ends and its reader returns (#293 F3)
        os.close(err_w)
        reader.join(10)
    assert not reader.is_alive() and proc.stderr.closed  # its reader closed it


class SilentPopen:
    """A `docker run` client that prints `first` (or nothing) and stays open until killed
    (#250 F46)."""

    def __init__(self, first=""):
        self.first = first

    def __call__(self, argv, **kw):
        self.killed, self.waits = threading.Event(), []
        killed, first = self.killed, self.first

        class Stream:
            closed = False

            def readline(self, size):
                return first or (killed.wait(30) and "")

            def read(self, size):
                return killed.wait(30) and ""

            def close(self):
                self.closed = True

        class Err(Stream):
            def readline(self, size):  # stderr is read by line (#291): open until killed
                return killed.wait(30) and ""

        self.stdin, self.stdout, self.stderr = Stream(), Stream(), Err()
        return self

    def poll(self):  # open until killed
        return -9 if self.killed.is_set() else None

    def kill(self):
        self.killed.set()

    def wait(self, timeout):
        self.waits.append(timeout)
        if not self.killed.wait(timeout):
            raise subprocess.TimeoutExpired("docker", timeout)


@pytest.mark.parametrize("first", ["", "Unable to find image\n"])
def test_a_silent_lock_client_is_killed_within_lock_wait(
    isolated, good, monkeypatch, capsys, first
):
    """#250 F46: SPEC §8.3's limit bounds the lock's start too: a stalled client is killed,
    silent or after a line other than `held`."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g, "_take_lock", TAKE_LOCK)
    monkeypatch.setattr(g, "LOCK_WAIT", 0.05)
    monkeypatch.setattr(g, "LOCK_STALE", 0.05)  # the least an attempt gets
    monkeypatch.setattr(g.subprocess, "Popen", popen := SilentPopen(first))
    start = time.monotonic()
    assert g.main(["down", "--ci"]) == 1
    assert time.monotonic() - start < 5
    assert "lock: its container seriatim-ppe-lock did not start within the wait for it" in (
        capsys.readouterr().err
    )
    assert popen.killed.is_set() and popen.waits[-1] == 30
    assert popen.stdin.closed and popen.stdout.closed and popen.stderr.closed
    assert docker.compose_verbs() == [] and not g._held


PIN = "ghcr.io/thurlow-research/python:3.12-slim@sha256:" + "a" * 64


class _Out:
    """A trial client's stdout: real UTF-8 decoding, any bad byte replaced, and universal
    newlines, as `_lock_client`'s. It is read on the client's reader threads, so the size of
    each read is recorded for the test's own thread to check (#288 F7, F13)."""

    def __init__(self, data):
        self.wrapped = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace")
        self.closed, self.kept, self.sizes = False, [], []

    def readline(self, size):
        self.sizes.append(size)
        self.kept.append(self.wrapped.readline(size))
        return self.kept[-1]

    def read(self, size):
        self.sizes.append(size)
        return self.wrapped.read(size)

    def close(self):
        self.closed = True


class _Pipe:
    """A trial client's stdin: its close is the lock's release, which the container waits on."""

    def __init__(self):
        self.closed, self.released = False, threading.Event()

    def close(self):
        self.closed = True
        self.released.set()


class _Trial:
    """A trial run's Docker client (#283, #288), the lock's own invocation, on the fake
    `clock`: each image ends after 4 s with its exit code (0 unless in CODE), except `slow*`,
    which stalls past any limit until killed, and `late`, which exits 1 as the clock reaches
    the shared limit. `py2` fails on its syntax; `odd` prints nothing; `noisy` a line before
    the handshake; `after` one after it, each line ended by a lone or paired CR (#288 F2);
    `latin` an undecodable line (#288 F3); `tail` an undecodable byte after the handshake in
    the same write, which the lock reads alike (#288 F2); `fails` the handshake, then exits 1
    (#288 F1); `flood` a first line longer than LOCK_LINE (#288 F7); `detached` the handshake,
    then exits 0 with its stdin still open (#288 F9); `overdue` exits 0 on its release, but
    0.12 s past its limit (#288 F11). An image that gives the handshake runs on until its
    stdin ends, as a held lock does: a wait before that spends the wait (#288 F9)."""

    OUT = {
        "py2": b"",
        "late": b"",
        "odd": b"",
        "noisy": b"Python 3.9 warning\nheld\n",
        "after": b"held\rexiting\r\n",
        "latin": b"\xe9t\xe9\n",
        "tail": b"held\n\xff\n",
        "flood": b"held" * 4096 + b"\n",
    }
    CODE = {"py2": 1, "late": 1, "fails": 1}

    def __init__(self, argv, clock, seen, **kw):
        assert kw == LOCK_CLIENT
        self.argv, self.clock, self.killed, self.waits = argv, clock, False, []
        self.image = argv[argv.index("python") - 1]
        self.tail = self.image[7:]
        self.stdin, self.stdout, self.stderr = (
            _Pipe(),
            _Out(self.OUT.get(self.tail, b"held\n")),
            _Out(b""),
        )
        seen.append(self)

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.killed:
            assert timeout == 30  # the reap, after the kill
            return -9
        self.limit = self.clock[0] + timeout
        if self.tail.startswith("slow"):
            self.clock[0] = self.limit
            raise subprocess.TimeoutExpired(self.argv, timeout)
        if not self.stdin.closed:  # waiting in sys.stdin.read() (#288 F6, F9)
            if self.tail == "detached":
                self.returncode = 0
                return 0
            self.clock[0] = self.limit
            raise subprocess.TimeoutExpired(self.argv, timeout)
        if self.tail == "overdue":
            self.clock[0] = self.limit + 0.12
        else:
            self.clock[0] = 1000.0 + g.LOCK_STALE if self.tail == "late" else self.clock[0] + 4
        self.returncode = self.CODE.get(self.tail, 0)
        return self.returncode

    def poll(self):  # its exit code once a wait has seen it end, or once killed
        return -9 if self.killed else getattr(self, "returncode", None)

    def kill(self):
        self.killed = True


LOCK_CLIENT = {  # how `_lock_client` starts the lock and each trial (#288 F2, F6, F10)
    "stdin": subprocess.PIPE,
    "stdout": subprocess.PIPE,
    "stderr": subprocess.PIPE,
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
    "start_new_session": True,
}


@pytest.mark.parametrize(
    ("cached", "local", "image", "tried"),
    [
        (True, "", PIN, []),
        (False, "sha256:old\nsha256:x\n", "sha256:old", ["sha256:old"]),
        (False, "", PIN, []),
        (1, "", "x", []),
        (1, "", "hub", []),  # #333: Docker Hub's python, even pinned, is not the mirror's
        # #283: a cached Python 2 image, or one that gives no handshake as its first line,
        # listed ahead of a usable one is passed over; an id listed once per tag is tried once.
        (
            False,
            "sha256:py2\nsha256:py2\nsha256:odd\nsha256:noisy\nsha256:latin\nsha256:new\n",
            "sha256:new",
            ["sha256:py2", "sha256:odd", "sha256:noisy", "sha256:latin", "sha256:new"],
        ),
        (False, "sha256:py2\nsha256:odd\n", PIN, ["sha256:py2", "sha256:odd"]),  # pulled
        # #288 F2: a line after the handshake is the lock's rule too.
        (False, "sha256:after\nsha256:new\n", "sha256:after", ["sha256:after"]),
        # #288 F1, F4: a failure as the shared limit ends is no pass, and starts no trial.
        (False, "sha256:late\nsha256:new\n", PIN, ["sha256:late"]),
        # #288 F1: the handshake, then a failed exit, is no pass.
        (False, "sha256:fails\nsha256:new\n", "sha256:new", ["sha256:fails", "sha256:new"]),
        # #288 F2: a bad byte after the handshake fails neither the trial nor the lock.
        (False, "sha256:tail\nsha256:new\n", "sha256:tail", ["sha256:tail"]),
        # #288 F7: a first line past LOCK_LINE is kept only that far, and is no handshake.
        (False, "sha256:flood\nsha256:new\n", "sha256:new", ["sha256:flood", "sha256:new"]),
        # #288 F4: a stall at its share leaves the rest to the image after it.
        (False, "sha256:slow\nsha256:new\n", "sha256:new", ["sha256:slow", "sha256:new"]),
        (False, "sha256:slow\n", PIN, ["sha256:slow"]),
        # #288 F9: the handshake, then an exit with stdin still open, holds no lock.
        (False, "sha256:detached\nsha256:new\n", "sha256:new", ["sha256:detached", "sha256:new"]),
        # #288 F11: a success past the trial's limit proves nothing.
        (False, "sha256:overdue\nsha256:new\n", "sha256:new", ["sha256:overdue", "sha256:new"]),
    ],
)
def test_the_lock_s_image_is_node_a_s_and_a_teardown_needs_no_registry(
    good, monkeypatch, cached, local, image, tried
):
    """#250 F43, F44: node-a's rendered pin; if Docker lacks it, a local python image, here
    cached by digest alone, which the CLI lists only with `--all`; #283, #288: the first one
    whose trial run, in the lock's limits, ends having given the lock's handshake, the trials
    sharing one LOCK_STALE limit, each given an equal share of what is left of it."""
    config = copy.deepcopy(good)
    config["services"] = {"aaa": {"image": "python:3.11@sha256:" + "b" * 64}} | config["services"]
    bad = {"x": "python:3.12", "hub": "python:3.12-slim@sha256:" + "a" * 64}
    config["services"]["node-a"]["image"] = bad.get(image, PIN)
    seen, removed, clock = [], [], [1000.0]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", lambda argv, **kw: _Trial(argv, clock, seen, **kw))

    def fake(*cmd, capture=False, until=None, input=None):
        if "config" in cmd:
            return json.dumps(config)
        if cmd[1] == "rm":
            assert cmd[2] == "-f" and capture and until == clock[0] + g.LOCK_STALE
            removed.extend(cmd[3:])
            return ""
        assert until is None
        if cmd[2:4] == ("inspect", "-f") and not cached:
            raise g.GuardError("docker image inspect ... exited 1: No such image")
        if cmd[2] == "inspect":
            assert cmd[-1] == PIN
        else:  # #333: the mirror's python, or Docker Hub's as an older checkout cached it
            refs = "--filter", "reference=ghcr.io/thurlow-research/python"
            assert cmd[-4:] == (*refs, "--filter", "reference=python")
        return local if cmd[2] == "inspect" or "--all" in cmd else ""  # digest-only: hidden

    monkeypatch.setattr(g, "run", fake)
    if image in bad:
        match = "no digest-pinned ghcr.io/thurlow-research/python image"
        with pytest.raises(g.GuardError, match=match):
            g.lock_image()
    else:
        assert g.lock_image() == image
    assert [t.image for t in seen] == tried
    names = []
    for t in seen:
        at = t.argv.index("--name")
        assert t.argv[:at] == ["docker", "run", "-i", "--rm", "--quiet", "--sig-proxy=false"]
        hello = [t.image, "python", "-c", f"{g.LOCK_HELLO}; sys.stdin.read()"]
        assert t.argv[at + 2 :] == [*g.LOCK_RUN, *hello]  # the lock's own (#288 F6)
        names.append(t.argv[at + 1])
        assert names[-1].startswith("seriatim-ppe-trial-") and t.limit <= 1000 + g.LOCK_STALE
        assert t.stdin.closed and t.stdout.closed and t.stderr.closed  # released, closed
        assert all(len(kept) <= g.LOCK_LINE for kept in t.stdout.kept)  # #288 F7
        # #288 F13: every read, made on a reader thread, is checked here, on the test's own
        assert t.stdout.sizes and t.stderr.sizes
        assert set(t.stdout.sizes) | set(t.stderr.sizes) == {g.LOCK_LINE}
    assert len(set(names)) == len(names)  # each trial's own container
    assert removed == [n for t, n in zip(seen, names, strict=True) if t.killed]  # #288 F5
    if tried and seen[0].tail == "detached":  # ended in its settle, the one wait (#288 F9)
        assert seen[0].waits == [g.LOCK_SETTLE]
    elif tried:  # an equal share of the limit at the first launch, but at least LOCK_TRIAL
        share = max(g.LOCK_STALE / len(dict.fromkeys(local.split())), g.LOCK_TRIAL)
        assert seen[0].limit == 1000 + share


def test_a_stalled_or_interrupted_trial_s_client_is_killed(monkeypatch):
    """#288 F4, F5: a trial still running at its limit fails, its client killed and reaped
    and its container named for removal; a Ctrl-C during a trial kills its client too."""
    clock, seen = [1000.0], []
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", lambda argv, **kw: _Trial(argv, clock, seen, **kw))
    stalled = []
    assert not g._runs_the_lock("sha256:slow", 1010.0, stalled)
    assert seen[0].killed and stalled == [seen[0].argv[seen[0].argv.index("--name") + 1]]
    # #288 F9: LOCK_SETTLE with its stdin open, then the rest of its share once released
    assert seen[0].waits == [1.0, 9.0, 30] and seen[0].stdin.closed and seen[0].stdout.closed
    real_wait = _Trial.wait

    def interrupted(self, timeout):
        if not self.killed:
            self.waits.append(timeout)
            raise KeyboardInterrupt
        return real_wait(self, timeout)

    monkeypatch.setattr(_Trial, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        g._runs_the_lock("sha256:new", 1020.0, stalled)  # 10 s after the stall
    assert seen[1].killed and stalled[1] == seen[1].argv[seen[1].argv.index("--name") + 1]
    # #288 F8: the interrupted client is reaped, its pipes closed, before the Ctrl-C goes on
    assert seen[1].waits == [1.0, 30] and seen[1].stdin.closed and seen[1].stdout.closed


def _name(trial):
    return trial.argv[trial.argv.index("--name") + 1]


@pytest.mark.parametrize("at", ["start", "reap"])
def test_a_trial_interrupted_as_it_starts_or_in_its_reap_is_ended(monkeypatch, at):
    """#288 F12: a Ctrl-C as the client's readers start, or in the reap after a stall,
    still leaves the client killed, its container named for removal and its pipes closed;
    a trial that ends by itself leaves no name."""
    clock, seen, stalled = [1000.0], [], []
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", lambda argv, **kw: _Trial(argv, clock, seen, **kw))
    assert g._runs_the_lock("sha256:new", 1010.0, stalled) and stalled == []
    if at == "start":
        real = g.threading.Thread

        class Interrupted(real):
            def start(self):
                raise KeyboardInterrupt

        monkeypatch.setattr(g.threading, "Thread", Interrupted)
    else:
        real_wait = _Trial.wait

        def reap_interrupted(self, timeout):
            if self.killed:
                self.waits.append(timeout)
                raise KeyboardInterrupt
            return real_wait(self, timeout)

        monkeypatch.setattr(_Trial, "wait", reap_interrupted)
    with pytest.raises(KeyboardInterrupt):
        g._runs_the_lock("sha256:slow", 1020.0, stalled)
    trial = seen[-1]
    assert trial.killed and stalled == [_name(trial)]
    assert trial.stdin.closed and trial.stdout.closed and trial.stderr.closed
    assert trial.waits[-1] == 30


def test_a_client_is_ended_once():
    """#288 self-review: a Ctrl-C in `_take_lock`'s reap gives the client no second reap."""
    kills = []
    proc = types.SimpleNamespace(
        kill=lambda: kills.append(1),
        wait=lambda timeout: -9,
        poll=lambda: -9 if kills else None,
        stdin=None,
        stdout=None,
        stderr=None,
    )
    client = g._Client(proc)
    g._end(client)
    g._end(client)
    assert kills == [1]


def test_a_client_interrupted_as_it_is_made_is_ended(monkeypatch):
    """#288 F12: a Ctrl-C once the client has launched, as its `_Client` is made and before
    either reader starts, still kills it, closes its stdin and names its trial for removal."""
    started, stalled = [], []
    script = "import sys; print('held', flush=True); sys.stdin.read()"
    monkeypatch.setattr(g.subprocess, "Popen", _recording(script, started))
    real, made = g._Client, []

    def interrupted(proc):
        made.append(proc)
        if len(made) == 1:  # the first: as it is made; the cleanup's own is let be
            raise KeyboardInterrupt
        return real(proc)

    monkeypatch.setattr(g, "_Client", interrupted)
    with pytest.raises(KeyboardInterrupt):
        g._runs_the_lock("sha256:new", time.monotonic() + 20, stalled)
    assert started[0].returncode is not None and started[0].stdin.closed
    assert started[0].stdout.closed and started[0].stderr.closed  # no reader: closed here
    assert len(stalled) == 1


def test_an_interrupted_late_lock_is_reaped_once(monkeypatch):
    """#288 F14: a Ctrl-C in the reap of a lock held too late gives no second kill or
    reap: the late branch ends its client through the same one-time cleanup."""
    clock = [899.5]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    popen = LateHeldPopen(clock, 1.0, 29.75, stuck=True)
    kills = []

    def kill():
        kills.append(clock[0])
        LateHeldPopen.kill(popen)

    def wait(timeout):
        popen.waits.append(timeout)
        raise KeyboardInterrupt

    monkeypatch.setattr(popen, "kill", kill)
    monkeypatch.setattr(popen, "wait", wait)
    monkeypatch.setattr(g.subprocess, "Popen", popen)
    with pytest.raises(KeyboardInterrupt):
        g._take_lock(PIN, 930.0)
    assert kills == [930.25] and popen.waits == [30]
    assert popen.stdin.closed and popen.stdout.closed and popen.stderr.closed


def test_a_trial_interrupted_before_its_timeout_kill_is_killed_and_reaped(monkeypatch):
    """#288 F17: a real client that ignores its stdin reaches its trial's limit; a Ctrl-C
    as `_end` checks whether to kill it still kills and reaps it once, closes its pipes and
    leaves its container named for removal, and then goes on."""
    started, stalled, polls = [], [], []
    script = "import time; print('held', flush=True); time.sleep(60)"  # its stdin ignored
    popen = subprocess.Popen  # the class, before the stand-in replaces its name
    real_poll, real_wait = popen.poll, popen.wait
    monkeypatch.setattr(g.subprocess, "Popen", _recording(script, started))

    def poll(self):
        polls.append(self.returncode)
        if len(polls) == 1:  # the first check, in `_end`, before any kill
            raise KeyboardInterrupt
        return real_poll(self)

    def wait(self, timeout=None):
        if polls:  # the reap, after the Ctrl-C
            reaps.append(timeout)
        return real_wait(self, timeout)

    reaps = []
    monkeypatch.setattr(popen, "poll", poll)
    monkeypatch.setattr(popen, "wait", wait)
    with pytest.raises(KeyboardInterrupt):
        g._runs_the_lock("sha256:new", time.monotonic() + 1.5, stalled)
    trial = started[0]
    assert polls[0] is None and trial.returncode is not None  # killed and reaped
    assert reaps == [30]  # one reap, after the kill
    assert len(stalled) == 1 and stalled[0].startswith("seriatim-ppe-trial-")
    assert trial.stdin.closed and trial.stdout.closed and trial.stderr.closed


def test_end_interrupted_before_its_kill_still_kills_and_reaps(monkeypatch):
    """#288 F17 (self-review): `_end` itself, with no caller to retry it: a Ctrl-C as it
    checks whether to kill a running client sends the one kill, reaps it, marks it ended
    and closes its pipes before the Ctrl-C goes on."""
    popen = subprocess.Popen
    script = "import time; print('held', flush=True); time.sleep(60)"
    monkeypatch.setattr(g.subprocess, "Popen", _real_client(script))
    client = g._lock_client("seriatim-ppe-trial-x", "sha256:new")
    assert client.said.wait(10) and client.line == ["held\n"]
    real_poll, real_kill = popen.poll, popen.kill
    polls, kills = [], []

    def poll(self):
        polls.append(self.returncode)
        if len(polls) == 1:
            raise KeyboardInterrupt
        return real_poll(self)

    def kill(self):
        kills.append(self.returncode)
        return real_kill(self)

    monkeypatch.setattr(popen, "poll", poll)
    monkeypatch.setattr(popen, "kill", kill)
    with pytest.raises(KeyboardInterrupt):
        g._end(client)
    assert client.ended and client.proc.returncode is not None and kills == [None]
    assert client.proc.stdin.closed and client.proc.stdout.closed and client.proc.stderr.closed
    g._end(client)  # once only
    assert kills == [None]


STARTUP_THEN_ERROR = (  # a line other than `held`, then, once its stdin ends, an error (F15)
    "import sys; print('starting', flush=True); sys.stdin.read(); "
    "sys.stderr.write('no lock here'); sys.exit(125)"
)


def test_another_first_line_releases_the_client_for_its_error(monkeypatch):
    """#288 F15: a first line other than `held` ends the client's stdin at once, as the
    lock's release does, so Docker's error comes then, not at the end of the wait."""
    monkeypatch.setattr(g.subprocess, "Popen", _real_client(STARTUP_THEN_ERROR))
    start = time.monotonic()
    assert g._take_lock("sha256:new", start + 20) == "no lock here"
    assert time.monotonic() - start < 10


def test_a_reader_closes_its_own_pipe_at_its_end():
    """#288 F16: a reader that outlasts its grace in `_close` (its join spent at once here)
    leaves its pipe open only until that pipe ends, and then closes it itself; `_close`
    closes stdin, and a pipe whose reader never started."""
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    proc = types.SimpleNamespace(
        stdin=io.StringIO(),
        stdout=open(out_r, encoding="utf-8"),  # noqa: SIM115 - the reader closes it
        stderr=open(err_r, encoding="utf-8"),  # noqa: SIM115 - the reader closes it
    )
    client = g._Client(proc)

    class Spent(threading.Thread):
        def join(self, timeout=None):
            if timeout == 5:  # the grace, spent: the writer keeps the pipe open
                return
            super().join(timeout)

    out = Spent(target=client.read_out, daemon=True)
    client.readers.append(out)
    out.start()
    os.write(out_w, b"held\n")
    assert client.said.wait(5) and client.line == ["held\n"]
    g._close(client)
    assert out.is_alive() and not proc.stdout.closed  # left to its reader
    assert proc.stdin.closed and proc.stderr.closed  # stderr's reader never started
    os.close(out_w)  # the pipe ends: its reader closes it
    out.join(10)  # a real wait, past the spent grace
    assert not out.is_alive() and proc.stdout.closed
    os.close(err_w)


def _real_client(script):
    """A Popen that runs `script` in this Python for the Docker client, with the pipes and
    decoding `_lock_client` asks for: real pipes, so a full one blocks (#288 F9, F10)."""
    real = subprocess.Popen

    def popen(argv, **kw):
        return real([sys.executable, "-c", script], **kw)

    return popen


NOISY = (  # 4 MiB on stderr before the handshake, then a read of stdin to its end (F10)
    "import sys; sys.stderr.write('w' * (4 << 20)); sys.stderr.flush(); "
    "print('held', flush=True); sys.stdin.read()"
)
DETACHED = "print('held', flush=True)"  # the handshake, then an exit, stdin open (F9)


def test_startup_diagnostics_block_neither_the_trial_nor_the_lock(monkeypatch):
    """#288 F10: a client that fills its stderr pipe before the handshake passes the trial
    and takes the lock alike, each reading stderr alongside, keeping only LOCK_LINE of it."""
    monkeypatch.setattr(g.subprocess, "Popen", _real_client(NOISY))
    stalled = []
    assert g._runs_the_lock("sha256:new", time.monotonic() + 20, stalled) and stalled == []
    got = g._take_lock("sha256:new", time.monotonic() + 20)
    assert not isinstance(got, str) and got.poll() is None
    got.stdin.close()
    assert got.wait(timeout=20) == 0


def test_dockers_error_is_kept_to_lock_line(monkeypatch):
    """#288 F10: Docker's error, read alongside, is kept to LOCK_LINE characters."""
    flood = "import sys; sys.stderr.write('e' * 100000); sys.exit(125)"
    monkeypatch.setattr(g.subprocess, "Popen", _real_client(flood))
    assert g._take_lock("sha256:new", time.monotonic() + 20) == "e" * g.LOCK_LINE


def test_a_client_that_acknowledges_and_exits_holds_no_lock(isolated, good, monkeypatch, capsys):
    """#288 F9: a client that says `held` and exits with its stdin still open fails its
    trial; one taken as the lock that has ended by then runs no command."""
    monkeypatch.setattr(g.subprocess, "Popen", _real_client(DETACHED))
    assert not g._runs_the_lock("sha256:new", time.monotonic() + 20, [])
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    monkeypatch.setattr(g, "lock_image", lambda: PIN)
    ended = types.SimpleNamespace(stdin=io.StringIO(), wait=lambda timeout: 0, poll=lambda: 0)
    monkeypatch.setattr(g, "_take_lock", lambda *_: ended)
    assert g.main(["down", "--ci"]) == 1
    assert "ended during this command" in capsys.readouterr().err
    assert docker.compose_verbs() == [] and not g._held


def _recording(script, started):
    real = _real_client(script)

    def popen(argv, **kw):
        started.append(real(argv, **kw))
        return started[-1]

    return popen


def test_a_trial_silent_at_its_share_is_killed(monkeypatch):
    """#288 F4: no first line by its share: the client is killed and named for removal."""
    started, stalled = [], []
    monkeypatch.setattr(g.subprocess, "Popen", _recording("import time; time.sleep(30)", started))
    assert not g._runs_the_lock("sha256:new", time.monotonic() + 0.2, stalled)
    assert len(stalled) == 1 and started[0].returncode is not None


def test_a_lock_attempt_interrupted_ends_its_client(monkeypatch):
    """#288 F12: a Ctrl-C during an attempt on the lock ends its client before going on."""
    started = []
    script = "import sys; print('held', flush=True); sys.stdin.read()"
    monkeypatch.setattr(g.subprocess, "Popen", _recording(script, started))

    def interrupted():
        raise KeyboardInterrupt

    until = time.monotonic() + 20
    monkeypatch.setattr(g.time, "monotonic", interrupted)
    with pytest.raises(KeyboardInterrupt):
        g._take_lock("sha256:new", until)
    assert started[0].returncode is not None and started[0].stdin.closed


def test_a_lock_that_ends_as_it_is_taken_is_no_lock(monkeypatch):
    """#288 F9: `held`, then an exit by the time it is checked: the lock is not taken."""
    popen = FakePopen("held\n")
    monkeypatch.setattr(popen, "poll", lambda: 0)
    monkeypatch.setattr(g.subprocess, "Popen", popen)
    assert g._take_lock(PIN, time.monotonic() + 5.0) == (
        "its container seriatim-ppe-lock ended as it took it, so it holds nothing"
    )


@pytest.mark.parametrize(
    ("local", "limits", "image"),
    [
        ("slow new", [1015, 1030], "sha256:new"),  # equal shares: new has its own
        ("slow py2 odd new", [1010, 1020, 1024, 1030], "sha256:new"),  # LOCK_TRIAL at least
        ("slow slow2 slow3 new", [1010, 1020, 1030], PIN),  # none started past the limit
    ],
)
def test_each_trial_s_share_and_a_failed_removal(good, monkeypatch, local, limits, image):
    """#288 F4: each trial is given an equal share of what is left of the limit, but at
    least LOCK_TRIAL of it; F5: a failed removal of stalled trials leaves the image chosen."""
    config = copy.deepcopy(good)
    config["services"]["node-a"]["image"] = PIN
    clock, seen = [1000.0], []
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(g.subprocess, "Popen", lambda argv, **kw: _Trial(argv, clock, seen, **kw))

    def fake(*cmd, capture=False, until=None, input=None):
        if "config" in cmd:
            return json.dumps(config)
        if cmd[2:4] == ("inspect", "-f"):
            raise g.GuardError("docker image inspect ... exited 1: No such image")
        if cmd[1] == "rm":
            raise g.GuardError("docker rm -f ... ran past its limit")
        return "".join(f"sha256:{x}\n" for x in local.split())

    monkeypatch.setattr(g, "run", fake)
    assert g.lock_image() == image
    assert [t.limit for t in seen] == limits


_CLEANUP_FAULTS = [
    OSError("docker: not found"),  # the removal's client failed to launch
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),  # its error undecodable
]


@pytest.mark.parametrize("fault", _CLEANUP_FAULTS, ids=["launch", "decode"])
@pytest.mark.parametrize("interrupted", [False, True], ids=["chosen", "in-flight"])
def test_a_failed_trial_cleanup_keeps_the_outcome(good, monkeypatch, fault, interrupted):
    """#290: after a stalled trial, a removal that fails to launch, or whose error cannot be
    decoded, leaves the image chosen as it was, and an exception already raised (a Ctrl-C
    in the next trial's launch) is the one that reaches the caller."""
    config = copy.deepcopy(good)
    config["services"]["node-a"]["image"] = PIN
    clock, seen, removals = [1000.0], [], []
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])

    def popen(argv, **kw):
        if interrupted and seen:  # the trial after the stalled one
            raise KeyboardInterrupt
        return _Trial(argv, clock, seen, **kw)

    monkeypatch.setattr(g.subprocess, "Popen", popen)

    def fake(*cmd, capture=False, until=None, input=None):
        if "config" in cmd:
            return json.dumps(config)
        if cmd[2:4] == ("inspect", "-f"):
            raise g.GuardError("docker image inspect ... exited 1: No such image")
        if cmd[1] == "rm":
            removals.append(cmd)
            raise fault
        return "sha256:slow\nsha256:new\n"

    monkeypatch.setattr(g, "run", fake)
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            g.lock_image()
    else:
        assert g.lock_image() == "sha256:new"
    assert seen[0].killed and len(removals) == 1  # the stalled trial's removal was tried


def test_the_lock_s_handshake_is_the_trial_s(monkeypatch):
    """#283, #288 F2, F6, F10: the lock's container is started as its image's trial was, bar
    its name: the same invocation, pipes, decoding and limits."""
    seen = []

    class Proc:
        def __init__(self, argv, **kw):
            seen.append((argv, kw))
            raise OSError("no docker here")

    monkeypatch.setattr(g.subprocess, "Popen", Proc)
    with pytest.raises(OSError):
        g._take_lock("sha256:new", time.monotonic() + 1)
    with pytest.raises(OSError):
        g._runs_the_lock("sha256:new", time.monotonic() + 1, [])
    (lock, lock_kw), (trial, trial_kw) = seen
    at = lock.index("--name")
    assert lock[at + 1] == g.LOCK_NAME and trial[at + 1].startswith("seriatim-ppe-trial-")
    assert lock[:at] + lock[at + 2 :] == trial[:at] + trial[at + 2 :]
    assert lock[-4:] == ["sha256:new", "python", "-c", f"{g.LOCK_HELLO}; sys.stdin.read()"]
    assert lock[at + 2 : -4] == list(g.LOCK_RUN)
    assert lock_kw == trial_kw == LOCK_CLIENT  # stderr read alike, too (#288 F10)


def test_a_bad_byte_after_the_handshake_still_holds_the_lock(monkeypatch):
    """#288 F2: the lock reads its first line as the trial does, so a bad byte after the
    handshake, in the same write, neither stops the lock nor passes only the trial."""

    class Proc:
        def __init__(self, argv, **kw):
            raw = io.BytesIO(b"held\n\xff\n")
            self.stdout = io.TextIOWrapper(raw, encoding=kw["encoding"], errors=kw["errors"])
            self.stdin, self.stderr = None, io.StringIO()

        def poll(self):
            return None  # running, its stdin open

    monkeypatch.setattr(g.subprocess, "Popen", Proc)
    assert isinstance(g._take_lock(PIN, time.monotonic() + 5.0), Proc)


def test_every_docker_call_uses_the_endpoint_checked(isolated, good, monkeypatch):
    """#250 F37: a context switched meanwhile cannot move a command to another daemon."""
    monkeypatch.setenv("DOCKER_CONTEXT", "other")
    docker = FakeDocker(good, context="unix:///run/checked.sock")
    seen = set()

    def watching(*cmd, capture=False):
        if cmd[:2] != ("docker", "context"):
            seen.add((os.environ.get("DOCKER_HOST"), os.environ.get("DOCKER_CONTEXT")))
        return docker(*cmd, capture=capture)

    monkeypatch.setattr(g, "run", watching)
    assert g.main(["down", "--ci"]) == 0
    assert seen == {("unix:///run/checked.sock", None)}


@pytest.mark.parametrize("version", ["2.40.3\n", None])
def test_a_compose_start_with_no_wait_stops_up_before_any_change(
    isolated, good, monkeypatch, capsys, version
):
    """#284 F17: Compose v2.40.3's `start` has no `--wait`; `up` refuses it before the keys.

    Its help's `--wait-timeout` is not `--wait`, and a failed version lookup still refuses.
    """
    docker = FakeDocker(good)
    docker.start_wait = False
    docker.compose_version = version
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 1
    err = capsys.readouterr().err
    shown = "2.40.3" if version else "(version unknown)"
    assert f"Docker Compose {shown} has no `compose start --wait`" in err
    assert "nothing was changed" in err
    assert docker.compose_verbs() == [] and not (isolated / "data" / "keys.json").exists()


def test_a_compose_start_with_wait_is_checked_first(isolated, good, monkeypatch):
    """#284 F17: the check is `up`'s first Docker command after the lock; no version asked."""
    docker = FakeDocker(good)
    monkeypatch.setattr(g, "run", docker)
    assert g.main(["up", "--ci"]) == 0
    first = next(i for i, c in enumerate(docker.calls) if c[:2] == ("docker", "compose"))
    assert docker.calls[first] == ("docker", "compose", "start", "--help")
    assert ("docker", "compose", "version", "--short") not in docker.calls
