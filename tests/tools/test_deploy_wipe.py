"""deploy.yml's PPE wipe (SPEC REQ-70), run as it is written against a fake `docker`.

The fake keeps containers, networks and volumes in a JSON file, filters them by exact label as
Docker does, and refuses to remove a volume a remaining container still holds, as
`docker volume rm` does (#297)."""

import json
import os
import shlex
import subprocess  # nosec B404 # runs this repo's own workflow script
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "seriatim-ppe"
COMPOSE = "com.docker.compose.project"
HELPER = "org.seriatim.ppe.first-init-run"

# The step uses bash 4's `mapfile`; macOS's own bash is 3.2.
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the wipe is a bash step on the Linux PPE runner",
)

FAKE_DOCKER = r"""
import json, os, sys

path = os.environ["FAKE_DOCKER_STATE"]
with open(path) as f:
    state = json.load(f)
args = sys.argv[1:]
fail = state.get("fail")
if fail and all(a in args for a in fail):
    sys.exit("fake docker: failing as told")


def match(item, filt):
    key, _, value = filt.removeprefix("label=").partition("=")
    return item["labels"].get(key) == value


def listing(kind):
    filt = args[args.index("--filter") + 1]
    for item in state[kind]:
        if match(item, filt):
            print(item["id"])


if args[:2] == ["ps", "-aq"]:
    listing("containers")
elif args[:2] == ["network", "ls"]:
    listing("networks")
elif args[:2] == ["volume", "ls"]:
    listing("volumes")
elif args[:2] == ["rm", "-f"]:
    ids = args[2:]
    if len(set(ids)) != len(ids):  # Docker fails the second removal: no such container
        sys.exit("fake docker: no such container")
    state["containers"] = [c for c in state["containers"] if c["id"] not in ids]
elif args[:2] == ["network", "rm"]:
    state["networks"] = [n for n in state["networks"] if n["id"] not in args[2:]]
elif args[:2] == ["volume", "rm"]:
    held = {v for c in state["containers"] for v in c.get("volumes", ())}
    if held & set(args[2:]):
        sys.exit("fake docker: volume is in use")
    state["volumes"] = [v for v in state["volumes"] if v["id"] not in args[2:]]
else:
    sys.exit(f"fake docker: unexpected {args}")
with open(path, "w") as f:
    json.dump(state, f)
"""


def wipe_script() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    steps = [s for job in workflow["jobs"].values() for s in job["steps"]]
    (step,) = [s for s in steps if s.get("name", "").startswith("Wipe the PPE project")]
    return step["run"]


def run_wipe(tmp_path: Path, state: dict) -> tuple[subprocess.CompletedProcess, dict]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = tmp_path / "fake_docker.py"
    fake.write_text(FAKE_DOCKER)
    # A bash stub, so no interpreter path has to fit a shebang line.
    docker = bindir / "docker"
    docker.write_text(
        f'#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} "$@"\n'
    )
    docker.chmod(0o755)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))
    env = {k: v for k, v in os.environ.items() if k != "BASH_ENV"}
    env.update(
        PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
        FAKE_DOCKER_STATE=str(state_file),
        SERIATIM_PPE_COMPOSE_PROJECT=PROJECT,
    )
    # GitHub runs a Linux `run:` step as `bash --noprofile --norc -eo pipefail {0}`.
    proc = subprocess.run(  # nosec B603, B607 # bash runs this repo's own workflow step
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", wipe_script()],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, json.loads(state_file.read_text())


def item(id_: str, owner: str = PROJECT, key: str = COMPOSE, **extra) -> dict:
    return {"id": id_, "labels": {key: owner}, **extra}


VOLUME = f"{PROJECT}_state-a"


def test_the_helper_label_is_the_one_ppe_guard_sets():
    """The wipe's helper label, and the project value it matches, are ppe_guard's own."""
    guard = (ROOT / "tools/ppe_guard.py").read_text()
    assert f'RUN_LABEL = "{HELPER}"' in guard
    assert f'PROJECT = "{PROJECT}"' in guard
    assert '"--label", f"{RUN_LABEL}={PROJECT}"' in guard
    assert f'helper="{HELPER}=$project"' in wipe_script()


def test_a_stranded_first_init_helper_is_wiped_with_the_volume_it_holds(tmp_path):
    """An `up` cut short between the helper's create and start leaves a helper with no
    Compose label holding the state volume; the wipe removes it, then the volume (#297)."""
    state = {
        "containers": [
            item("a" * 64, volumes=[VOLUME]),
            item("b" * 64, key=HELPER, volumes=[VOLUME]),
        ],
        "networks": [item("net")],
        "volumes": [item(VOLUME)],
    }
    proc, after = run_wipe(tmp_path, state)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert after == {"containers": [], "networks": [], "volumes": []}
    assert f"wiped PPE project {PROJECT}" in proc.stdout


def test_another_projects_helper_and_volume_are_left_alone(tmp_path):
    """The helper's label must carry this project's name exactly: another project's helper,
    and the volume it holds, stay."""
    other = item("c" * 64, owner=f"{PROJECT}-other", key=HELPER, volumes=["other_state-a"])
    other_volume = item("other_state-a", owner=f"{PROJECT}-other")
    state = {
        "containers": [item("b" * 64, key=HELPER, volumes=[VOLUME]), other],
        "networks": [],
        "volumes": [item(VOLUME), other_volume],
    }
    proc, after = run_wipe(tmp_path, state)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert after == {"containers": [other], "networks": [], "volumes": [other_volume]}


def test_a_container_with_both_labels_is_removed_once(tmp_path):
    """Both listings name it; the wipe removes it once, as Docker fails a repeated id."""
    both = {"id": "d" * 64, "labels": {COMPOSE: PROJECT, HELPER: PROJECT}, "volumes": [VOLUME]}
    state = {"containers": [both], "networks": [], "volumes": [item(VOLUME)]}
    proc, after = run_wipe(tmp_path, state)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert after == {"containers": [], "networks": [], "volumes": []}


@pytest.mark.parametrize("label", [COMPOSE, HELPER])
def test_a_failed_container_listing_stops_the_job(tmp_path, label):
    """Either listing failing aborts the job; neither is taken as an empty list."""
    state = {
        "containers": [item("b" * 64, key=HELPER, volumes=[VOLUME])],
        "networks": [],
        "volumes": [item(VOLUME)],
        "fail": ["ps", f"label={label}={PROJECT}"],
    }
    proc, after = run_wipe(tmp_path, state)
    assert proc.returncode != 0
    assert "listing PPE containers failed" in proc.stdout
    assert after["volumes"] == [item(VOLUME)]
