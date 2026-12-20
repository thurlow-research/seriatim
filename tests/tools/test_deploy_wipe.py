"""deploy.yml's PPE wipe (SPEC REQ-70), run as it is written against a fake `docker`.

The fake keeps containers, networks and volumes in a JSON file, filters them by exact label as
Docker does, and refuses to remove a volume a remaining container still holds, as
`docker volume rm` does (#297)."""

import importlib.util
import json
import os
import shlex
import shutil
import subprocess  # nosec B404 # runs this repo's own workflow script
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
# A project no deployment uses: if a regression let the step reach the real docker, it would
# find nothing of the PPE project's to remove.
PROJECT = "seriatim-ppe-wipetest"
COMPOSE = "com.docker.compose.project"

if "ppe_guard" not in sys.modules:  # test_ppe_guard.py loads it the same way
    _spec = importlib.util.spec_from_file_location("ppe_guard", ROOT / "tools/ppe_guard.py")
    sys.modules["ppe_guard"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["ppe_guard"])
guard = sys.modules["ppe_guard"]


def emitted_helper_label() -> tuple[str, str]:
    """The `--label` that ppe_guard's first-init run puts on its container, as (key, value)."""
    inspected = "\t".join(["image", "1000000000", str(1024**3), json.dumps(["A=b"])])
    saved = guard.run
    guard.run = lambda *a, **k: inspected
    try:
        cmd, _ = guard.first_init_run("node-a", "arg")
    finally:
        guard.run = saved
    key, _, value = cmd[cmd.index("--label") + 1].partition("=")
    return key, value


HELPER, HELPER_PROJECT = emitted_helper_label()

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
    # Stricter than Docker, whose `rm -f` ignores an id it no longer finds: a repeated id
    # here fails the test, so the wipe must remove each container once.
    if len(set(ids)) != len(ids):
        sys.exit("fake docker: an id repeated in one removal")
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


def run_wipe(
    tmp_path: Path,
    state: dict,
    docker_executable: bool = True,
    before: str = "",
    extra_env: dict | None = None,
) -> tuple[subprocess.CompletedProcess, dict]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = tmp_path / "fake_docker.py"
    fake.write_text(FAKE_DOCKER)
    bash = shutil.which("bash")
    sort = shutil.which("sort")
    assert bash is not None and sort is not None
    # A bash stub, so no Python interpreter path has to fit a shebang line.
    docker = bindir / "docker"
    docker.write_text(
        f'#!{bash}\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} "$@"\n'
    )
    docker.chmod(0o755 if docker_executable else 0o644)
    # The step's only other command; a link runs from its own mount, not tmp_path's.
    (bindir / "sort").symlink_to(sort)
    if before:  # the earlier steps need git
        git_bin = shutil.which("git")
        assert git_bin is not None
        (bindir / "git").symlink_to(git_bin)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))
    # Nothing inherited: an exported shell function (BASH_FUNC_docker%%) outranks PATH, and
    # one that calls the real docker would wipe this machine's PPE project. PATH is the stub
    # directory alone: if the stub cannot run (tmp_path on a noexec mount), bash fails on it
    # rather than finding the system docker.
    env = {
        "PATH": str(bindir),
        "FAKE_DOCKER_STATE": str(state_file),
        "SERIATIM_PPE_COMPOSE_PROJECT": PROJECT,
        **(extra_env or {}),
    }
    # GitHub runs a Linux `run:` step as `bash --noprofile --norc -eo pipefail {0}`.
    proc = subprocess.run(  # nosec B603 # bash runs this repo's own workflow step
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", before + wipe_script()],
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


def test_ppe_guard_labels_its_helper_with_the_ppe_project():
    """ppe_guard's first-init run carries the PPE project as its label's value; the fixtures
    below use that emitted label key, so the stranded-helper test checks the wipe selects it."""
    assert HELPER_PROJECT == guard.PROJECT


def test_a_docker_stub_that_cannot_run_fails_closed(tmp_path):
    """A stub bash cannot execute (as on a noexec tmp_path) is the only docker on PATH: the
    listing fails and nothing is removed, rather than the system docker being found."""
    state = {
        "containers": [item("b" * 64, key=HELPER, volumes=[VOLUME])],
        "networks": [],
        "volumes": [item(VOLUME)],
    }
    proc, after = run_wipe(tmp_path, state, docker_executable=False)
    assert proc.returncode != 0
    assert "listing PPE containers failed" in proc.stdout
    # bash names the one docker it found, the stub, and cannot run it.
    assert f"{tmp_path / 'bin' / 'docker'}: Permission denied" in proc.stderr
    assert after == state


def test_an_exported_docker_function_gets_no_call(tmp_path, monkeypatch):
    """The step runs with none of the caller's environment, so an exported `docker`
    function, which bash would call before the fake on PATH, is never seen."""
    monkeypatch.setenv("BASH_FUNC_docker%%", "() {  echo intercepted; exit 7\n}")
    state = {
        "containers": [item("b" * 64, key=HELPER, volumes=[VOLUME])],
        "networks": [],
        "volumes": [item(VOLUME)],
    }
    proc, after = run_wipe(tmp_path, state)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "intercepted" not in proc.stdout
    assert after == {"containers": [], "networks": [], "volumes": []}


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
    """Both listings name it; the wipe removes it once (the fake fails a repeated id)."""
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


def obsolete_script() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    steps = [s for job in workflow["jobs"].values() for s in job["steps"]]
    (step,) = [s for s in steps if s.get("name") == "Refuse an obsolete deployment"]
    return step["run"]


def _no_user_config(repo: Path) -> dict[str, str]:
    # GIT_CONFIG_GLOBAL needs Git 2.32; older Git finds user configuration through the home
    # and XDG directories, so point those at the (config-free) repository directory too.
    return {"HOME": str(repo), "USERPROFILE": str(repo), "XDG_CONFIG_HOME": str(repo)}


def git(repo: Path, *args: str) -> str:
    git_bin = shutil.which("git")
    assert git_bin is not None
    # Every inherited GIT_* variable goes (GIT_CONFIG_COUNT and its entries set command-scope
    # configuration, such as commit signing, that the config-file overrides do not reach).
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", **_no_user_config(repo))
    done = subprocess.run(  # nosec B603 # git on a throwaway repository
        [git_bin, "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env
    )
    return done.stdout.strip()


def run_obsolete(repo: Path, branch: str, sha: str) -> subprocess.CompletedProcess:
    bash = shutil.which("bash")
    git_bin = shutil.which("git")
    assert bash is not None and git_bin is not None
    env = {
        "PATH": str(Path(git_bin).parent),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        **_no_user_config(repo),
        "REF_NAME": branch,
        "SHA": sha,
    }
    return subprocess.run(  # nosec B603 # bash runs this repo's own workflow step
        [bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", obsolete_script()],
        env=env,
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def promoted(tmp_path):
    """A repository whose `origin/ppe` tip is B, promoted after A: returns (repo, A, B)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "t")
    git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--allow-empty", "-m", "b")
    second = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/ppe", second)
    return repo, first, second


def test_an_older_promotions_run_is_refused_before_any_wipe(promoted):
    """A run for promotion A, approved after promotion B moved the branch, stops here (#251)."""
    repo, first, _ = promoted
    proc = run_obsolete(repo, "ppe", first)
    assert proc.returncode != 0
    assert "obsolete deployment" in proc.stdout  # quality-ok: tip mismatch vs other #251


def test_the_current_tip_is_allowed_to_deploy(promoted):
    repo, _, second = promoted
    proc = run_obsolete(repo, "ppe", second)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_a_missing_branch_tip_fails_closed(promoted):
    repo, _, second = promoted
    proc = run_obsolete(repo, "prod", second)
    assert proc.returncode != 0
    assert "cannot read the current prod tip" in proc.stdout  # quality-ok: fail-closed #251


def test_the_obsolete_check_runs_before_the_wipe_in_the_job_that_owns_it():
    """Checkout, then the guard, then the wipe, in one job's steps (a wipe in another job would
    run independently of the guard)."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    owners = [
        name
        for name, job in workflow["jobs"].items()
        if any(s.get("name", "").startswith("Wipe the PPE project") for s in job["steps"])
    ]
    assert len(owners) == 1
    job = workflow["jobs"][owners[0]]
    assert "needs" not in job  # nothing orders it behind a different job's guard
    names = [s.get("name", "") for s in job["steps"]]
    wipe = next(i for i, n in enumerate(names) if n.startswith("Wipe the PPE project"))
    assert names.index("Check out the pushed commit") < names.index("Refuse an obsolete deployment")
    assert names.index("Refuse an obsolete deployment") < wipe
    guards = [n for n in names if n == "Refuse an obsolete deployment"]
    assert len(guards) == 1


def test_a_refused_guard_stops_the_job_before_the_wipe():
    """A failing guard must fail the job and the wipe must run only after every earlier step
    succeeded: no `continue-on-error`, no `if:` on the guard, no status function in the wipe's
    condition, and the guard's script stops on its first error (#251)."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    job = next(
        j
        for j in workflow["jobs"].values()
        if any(s.get("name", "").startswith("Wipe the PPE project") for s in j["steps"])
    )
    assert not job.get("continue-on-error")
    steps = job["steps"]
    wipe_at = next(
        i for i, s in enumerate(steps) if s.get("name", "").startswith("Wipe the PPE project")
    )
    guard_at = next(
        i for i, s in enumerate(steps) if s.get("name") == "Refuse an obsolete deployment"
    )
    guard, wipe = steps[guard_at], steps[wipe_at]
    assert guard_at < wipe_at
    # Every step from the guard up to the wipe is one that a failure stops the job at.
    for step in steps[guard_at : wipe_at + 1]:
        assert not step.get("continue-on-error"), step.get("name")
    assert "if" not in guard  # runs on the default success() condition
    assert "shell" not in guard  # the default bash -e shell, plus the script's own flags
    assert guard["run"].lstrip().startswith("set -euo pipefail")
    condition = str(wipe.get("if", ""))
    for status in ("always()", "failure()", "cancelled()", "success()"):
        assert status not in condition  # a wipe that ignored the guard's failure
    assert condition == "github.ref_name == 'ppe'"  # quality-ok: exact expression #251


def test_a_run_for_an_older_promotion_reaches_no_wipe_call(promoted, tmp_path):
    """The two real step scripts back to back, as the runner runs them (a failed step stops the
    job), against the fake docker's state: a stale push leaves every resource and logs no call
    that changes the state (#251)."""
    repo, first, second = promoted
    state = {
        "containers": [item("a" * 64, volumes=[VOLUME])],
        "networks": [item("net")],
        "volumes": [item(VOLUME)],
    }
    before = f"( cd {shlex.quote(str(repo))}\n{obsolete_script()}\n)\n"
    proc, after = run_wipe(
        tmp_path, state, before=before, extra_env={"REF_NAME": "ppe", "SHA": first}
    )
    assert proc.returncode != 0
    assert "obsolete deployment" in proc.stdout  # quality-ok: stale run stops pre-wipe #251
    assert "wiped PPE project" not in proc.stdout  # quality-ok: wipe never ran #251
    assert after == state
    # The same chain with the current tip does wipe, so the refusal above is the guard's.
    (tmp_path / "ok").mkdir()
    proc, after = run_wipe(
        tmp_path / "ok", state, before=before, extra_env={"REF_NAME": "ppe", "SHA": second}
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert after == {"containers": [], "networks": [], "volumes": []}


def test_a_different_ref_cannot_stand_in_for_the_missing_tracking_ref(promoted):
    """With refs/remotes/origin/ppe absent, a tag or branch named like it must not satisfy the
    check: only the exact tracking ref counts (#251)."""
    repo, first, second = promoted
    git(repo, "update-ref", "-d", "refs/remotes/origin/ppe")
    # A revision-name search of the full name also tries it under refs/heads/ and refs/tags/.
    git(repo, "update-ref", "refs/heads/refs/remotes/origin/ppe", first)
    git(repo, "update-ref", "refs/tags/refs/remotes/origin/ppe", first)
    proc = run_obsolete(repo, "ppe", first)
    assert proc.returncode != 0
    assert "cannot read the current ppe tip" in proc.stdout  # quality-ok: exact ref #251


def test_the_checkout_keeps_every_branch_the_tip_check_reads():
    """The tip check reads refs/remotes/origin/<branch>, which only a full-depth checkout of
    the pushed SHA refreshes on the persistent runner (#251)."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    steps = [s for job in workflow["jobs"].values() for s in job["steps"]]
    (checkout,) = [s for s in steps if s.get("name") == "Check out the pushed commit"]
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["ref"] == "${{ github.sha }}"  # quality-ok: the pinned ref #251
