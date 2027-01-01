"""Where CI's jobs run (SPEC §7.9): Linux jobs in the single-use VM runner group."""

import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).parents[2]
_SPEC = importlib.util.spec_from_file_location("mutation_gate", ROOT / "tools/ci/mutation.py")
assert _SPEC is not None and _SPEC.loader is not None
mutation = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mutation)
WORKFLOWS = ROOT / ".github/workflows"
ROUTE = (
    "vars.ENGSYS_VM_LABEL && (!startsWith(github.event_name, 'pull_request') || "
    "github.event.pull_request.head.repo.full_name == github.repository) && fromJSON(format("
    """'{{"group":"engsys-vm","labels":{0}}}', toJSON(vars.ENGSYS_VM_LABEL))) || 'ubuntu-26.04'"""
)
VM = "${{ " + ROUTE + " }}"
MATRIX = "${{ matrix.os == 'ubuntu-26.04' && (" + ROUTE + ") || matrix.os }}"
# release.yml stays hosted: installers refuse an attestation from a self-hosted runner
# (REQ-68a). deploy.yml runs on the deployment hosts' own runners (§7.8).
ELSEWHERE = {"release.yml", "deploy.yml"}


def jobs(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    found: dict[str, Any] = loaded["jobs"]
    return found


ROUTED = [
    (path.name, job)
    for path in sorted(WORKFLOWS.glob("*.yml"))
    if path.name not in ELSEWHERE
    for job in jobs(path.name)
    # The ppe is hosted: no run of it has passed on a VM. `test` is Windows and macOS only.
    # `thresholds` helps decide a merge and holds a token: hosted by design.
    if (path.name, job)
    not in {("ci.yml", "ppe"), ("ci.yml", "test"), ("data-checks.yml", "thresholds")}
]


@pytest.mark.parametrize(("workflow", "name"), ROUTED)
def test_a_linux_job_runs_on_the_vm_label_with_a_time_limit(workflow: str, name: str) -> None:
    job = jobs(workflow)[name]
    systems = job.get("strategy", {}).get("matrix", {}).get("os")
    assert job["runs-on"] == (MATRIX if systems else VM)
    assert 0 < job["timeout-minutes"] < 350  # a VM lives 360 minutes, waiting included


def evaluate(expression: str, context: dict[str, object]) -> object:
    """A `runs-on` expression as GitHub evaluates it, for the operators the routes use.

    It is read as Python, whose `and`, `or` and `not` return what `&&`, `||` and `!` do.
    A missing property is null, and strings compare without case, as on GitHub.
    """

    def lookup(path: str) -> object:
        found: object = context
        for part in path.split("."):
            found = found.get(part) if isinstance(found, dict) else None
        return found

    body = expression.removeprefix("${{ ").removesuffix(" }}")
    body = (
        body.replace("&&", " and ").replace("||", " or ").replace("!startsWith", " not startsWith")
    )
    body = re.sub(r"\b(?:github|matrix|vars)(?:\.\w+)+", r"lookup('\g<0>')", body)
    functions: dict[str, Callable[..., object]] = {
        "lookup": lookup,
        "format": str.format,
        "toJSON": json.dumps,
        "fromJSON": json.loads,
        "startsWith": lambda text, prefix: str(text).lower().startswith(str(prefix).lower()),
    }

    def fold(found: object) -> object:
        return found.lower() if isinstance(found, str) else found

    def value(node: ast.expr) -> object:
        match node:
            case ast.Constant():
                return node.value
            case ast.BoolOp():
                # `and` stops at the first falsy operand, `or` at the first truthy one.
                stops_at = isinstance(node.op, ast.Or)
                for operand in node.values:
                    found = value(operand)
                    if bool(found) is stops_at:
                        break
                return found
            case ast.UnaryOp(op=ast.Not()):
                return not value(node.operand)
            case ast.Compare(ops=[ast.Eq()], comparators=[right]):
                return fold(value(node.left)) == fold(value(right))
            case ast.Call(func=ast.Name(id=function)):
                return functions[function](*map(value, node.args))
        raise AssertionError(f"unmodelled operator: {ast.dump(node)}")

    return value(ast.parse(body.strip(), mode="eval").body)


def pull_request(head: str | None) -> dict[str, object]:
    repo = None if head is None else {"full_name": head}
    return {"pull_request": {"head": {"repo": repo}}}


@pytest.mark.parametrize(("workflow", "name"), ROUTED)
@pytest.mark.parametrize(
    ("event_name", "event", "pooled"),
    [
        *[
            pytest.param(kind, event, pooled, id=f"{kind}-{case}")
            for kind in ("pull_request", "pull_request_target")
            for case, event, pooled in [
                ("same-repository", pull_request("o/r"), True),
                ("same-repository-other-case", pull_request("O/R"), True),
                ("fork", pull_request("fork/r"), False),
                ("missing-head-repository", pull_request(None), False),  # a deleted fork
                ("missing-pull-request", {}, False),
            ]
        ],
        *[pytest.param(kind, {}, True, id=kind) for kind in ("push", "schedule")],
        pytest.param("workflow_dispatch", {}, True, id="workflow_dispatch"),
    ],
)
def test_only_this_repositorys_runs_reach_the_vm_pool(
    workflow: str, name: str, event_name: str, event: dict[str, object], pooled: bool
) -> None:
    context: dict[str, object] = {
        "github": {"repository": "o/r", "event_name": event_name, "event": event},
        "vars": {"ENGSYS_VM_LABEL": "vm"},
        "matrix": {"os": "ubuntu-26.04"},
    }
    chosen = evaluate(jobs(workflow)[name]["runs-on"], context)
    assert chosen == ({"group": "engsys-vm", "labels": "vm"} if pooled else "ubuntu-26.04")
    # With the variable unset (empty, to an expression), every run is hosted.
    context["vars"] = {"ENGSYS_VM_LABEL": ""}
    assert evaluate(jobs(workflow)[name]["runs-on"], context) == "ubuntu-26.04"


def test_the_ppe_stays_on_a_github_hosted_runner() -> None:
    assert jobs("ci.yml")["ppe"]["runs-on"] == "ubuntu-26.04"


@pytest.mark.parametrize("label", ["vm", 'a "quoted" label', "back\\slash"])
def test_the_label_is_a_json_value_in_the_group_selector(label: str) -> None:
    """`format` and `str.format` share `{{`, `}}` and `{0}`; `toJSON` is `json.dumps` here."""
    found = re.search(r"format\('(.*)', toJSON\(vars\.ENGSYS_VM_LABEL\)\)", ROUTE)
    assert found is not None
    selector = json.loads(found.group(1).format(json.dumps(label)))
    assert selector == {"group": "engsys-vm", "labels": label}


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on Linux")
@pytest.mark.parametrize(
    ("workflow", "name"),
    [
        ("ci.yml", "test-linux"),
        ("ci.yml", "test-quality-types"),
        ("ci.yml", "td-test-ids"),
        ("ppe-mirror.yml", "mirror"),
    ],
)
@pytest.mark.parametrize(("failures", "installed"), [(0, True), (5, True), (6, False)])
def test_the_tools_are_installed_only_after_the_index_refreshes(
    tmp_path: Path, workflow: str, name: str, failures: int, installed: bool
) -> None:
    stubs = f"""
    sleep() {{ :; }}
    sudo() {{
      case " $* " in
        *" update --error-on=any "*) echo x >> tries; [ "$(wc -l < tries)" -gt {failures} ];;
        *" update "*) ;;  # plain `update` exits 0 even when a fetch fails
        *) echo "$*" >> installs ;;
      esac
    }}
    """
    step = jobs(workflow)[name]["steps"][0]["run"]
    done = subprocess.run(["bash", "-ec", stubs + step], cwd=tmp_path, check=False)
    assert (done.returncode == 0) is installed
    assert (tmp_path / "installs").exists() is installed


def test_release_jobs_stay_on_github_hosted_runners() -> None:
    assert {job["runs-on"] for job in jobs("release.yml").values()} == {"ubuntu-26.04"}


@pytest.mark.parametrize("workflow", sorted(path.name for path in WORKFLOWS.glob("*.y*ml")))
def test_every_ubuntu_label_is_the_pinned_release(workflow: str) -> None:
    """SPEC §7.9: hosted Linux jobs stay on the development host's Ubuntu release."""
    for name, job in jobs(workflow).items():
        where = [job.get("runs-on"), job.get("strategy", {}).get("matrix")]
        assert set(re.findall(r"ubuntu-[\w.]+", json.dumps(where))) <= {"ubuntu-26.04"}, name


@pytest.mark.parametrize(
    ("workflow", "name", "packages"),
    [
        ("ci.yml", "test-linux", {"shellcheck"}),
        ("ci.yml", "test-quality-types", {"shellcheck"}),
        ("ci.yml", "td-test-ids", {"gh"}),
        ("ppe-mirror.yml", "mirror", {"skopeo"}),
    ],
)
def test_a_job_installs_what_the_vm_image_lacks_before_its_other_steps(
    workflow: str, name: str, packages: set[str]
) -> None:
    step = jobs(workflow)[name]["steps"][0]
    hosted_has_them = "runner.environment == 'self-hosted'"
    assert step["if"] == hosted_has_them
    assert packages <= set(step["run"].split())


@pytest.mark.parametrize("name", ["test-quality-types"])
def test_a_job_that_runs_compose_installs_the_same_pinned_release(name: str) -> None:
    first, compose = jobs("ci.yml")[name]["steps"][:2]
    reference = jobs("ci.yml")["test-linux"]["steps"][1]
    assert compose["if"] == first["if"]
    assert compose["run"] == reference["run"]


@pytest.mark.parametrize("name", ["mutation", "mutation-report"])
def test_the_merge_accepts_the_needs_its_job_gives_it(name: str) -> None:
    """The workflow's `needs` and the script's expectation of them must not drift apart."""
    needs = {job: {"result": "success"} for job in jobs("ci.yml")[name]["needs"]}
    mutation.check_needs(needs, 1)


def coverage_step(
    tmp_path: Path, committed: bytes, combined: float, branch: float, branches: int
) -> subprocess.CompletedProcess[str]:
    """Run test-linux's coverage step on a commit of its own whose gates.toml is ``committed``."""
    totals = {
        "percent_covered": combined,
        "percent_branches_covered": branch,
        "num_branches": branches,
        "covered_branches": branches,
    }
    (tmp_path / "coverage-node.json").write_text(json.dumps({"totals": totals}), encoding="utf-8")
    step = jobs("ci.yml")["test-linux"]["steps"][-1]["run"]
    bash = shutil.which("bash")
    assert bash is not None
    # The step runs `python3`; make that this interpreter, however the developer's is installed.
    (tmp_path / "python3").symlink_to(sys.executable)
    git = shutil.which("git")
    assert git is not None
    (tmp_path / "git").symlink_to(git)
    # A repository of its own: the step reads the minimum from the commit, not the file.
    repo = tmp_path / "repo"
    (repo / "ci").mkdir(parents=True)
    (repo / "ci/gates.toml").write_bytes(committed)
    command = [
        git,
        "-C",
        str(repo),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    for arguments in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "gates"]):
        subprocess.run([*command, *arguments], check=True)
    (repo / "ci/gates.toml").write_text("[thresholds]\ncoverage = 1\n", encoding="utf-8")
    env = {"RUNNER_TEMP": str(tmp_path), "PATH": str(tmp_path), "GITHUB_SHA": "HEAD"}
    return subprocess.run(
        [bash, "-ec", step], cwd=repo, env=env, check=False, capture_output=True, text=True
    )


# Minimums other than 80, so a step that ignored the file would get some of these wrong.
@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on Linux")
@pytest.mark.parametrize(
    ("minimum", "combined", "branch", "branches", "passes"),
    [
        (90, 90, 90, 10, True),
        (90, 89.996, 95, 10, False),
        (90, 95, 89.9, 10, False),
        (60, 60, 60, 10, True),
        (60, 100, 100, 0, False),
    ],
)
def test_the_coverage_step_holds_both_gates(
    tmp_path: Path, minimum: int, combined: float, branch: float, branches: int, passes: bool
) -> None:
    committed = f"[thresholds]\ncoverage = {minimum}\n".encode()
    done = coverage_step(tmp_path, committed, combined, branch, branches)
    assert (done.returncode == 0) is passes, done.stderr
    # Unrounded, or 79.996 shows as 80.00 beside "below 80 %".
    # With no branches measured, the step stops before it prints.
    line = f"combined coverage {combined} %, branch coverage {branch} %"
    assert done.stdout.count(line) == min(branches, 1)


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on Linux")
@pytest.mark.parametrize(
    "committed",
    [b"", b"thresholds = 1\n", b"[thresholds]\rcoverage = 80\r", b"\xff"],
)
def test_the_coverage_step_names_an_unreadable_threshold(tmp_path: Path, committed: bytes) -> None:
    done = coverage_step(tmp_path, committed, 100, 100, 10)
    assert done.returncode != 0
    assert done.stderr.strip() == (  # quality-ok: the log line #544
        "::error::ci/gates.toml has no readable coverage threshold"
    )


@pytest.mark.parametrize("workflow", sorted(path.name for path in WORKFLOWS.glob("*.yml")))
def test_every_needed_job_is_declared(workflow: str) -> None:
    """Actions rejects the whole workflow, and runs no job, when `needs` names a missing one."""
    found = jobs(workflow)
    for name, job in found.items():
        needs = job.get("needs", [])
        wanted = {needs} if isinstance(needs, str) else set(needs)
        assert wanted <= found.keys(), name


def test_mutation_waits_for_the_linux_tests_and_coverage_alone() -> None:
    found = jobs("ci.yml")
    assert found["mutation-plan"]["needs"] == "test-linux"
    assert found["test"]["strategy"]["matrix"]["os"] == ["windows-latest", "macos-latest"]
    # Or the two legs run somewhere else.
    assert found["test"]["runs-on"] == "${{ matrix.os }}"  # quality-ok: workflow text #509


@pytest.mark.parametrize(
    ("event", "head_repo", "refused"),
    [
        ("pull_request_target", "o/r", False),
        ("pull_request_target", "fork/r", True),
        ("pull_request_target", "", True),  # a deleted fork
        ("push", "", False),
    ],
)
def test_another_repositorys_pull_request_is_refused(
    event: str, head_repo: str, refused: bool
) -> None:
    context = {
        "github.event_name": event,
        "github.event.pull_request.head.repo.full_name": head_repo,
        "github.event.pull_request.base.repo.full_name": "o/r",
        "github.repository": "o/r",
    }
    step = jobs("private-terms.yml")["private-terms"]["steps"][0]
    # The step's own env expressions, resolved as GitHub would: each is one context value.
    env = {}
    for name, value in step["env"].items():
        # Without the whole `${{ }}` wrapper, Actions passes the text itself.
        expression = re.fullmatch(r"\$\{\{ ([\w.]+) \}\}", value)
        assert expression is not None, value
        env[name] = context[expression.group(1)]
    bash = shutil.which("bash")  # found on the developer's PATH, not the child's
    assert bash is not None
    done = subprocess.run(
        [bash, "-ec", step["run"]],
        env={**env, "PATH": "/usr/bin:/bin"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # both reach the public job log
        text=True,
        check=False,
    )
    assert (done.returncode != 0) is refused
    assert done.stdout == ("::error::maintainer scan needed\n" if refused else "")


def mentions_secrets(node: object) -> bool:
    """Whether any key or string under `node` names the `secrets` context, in any form."""
    if isinstance(node, dict):
        return any(mentions_secrets(item) for pair in node.items() for item in pair)
    if isinstance(node, list):
        return any(mentions_secrets(item) for item in node)
    # Context names are case-insensitive, and `secrets['X']` has no `secrets.` in it.
    return re.search(r"\bsecrets\b", str(node), re.IGNORECASE) is not None


@pytest.mark.parametrize(
    ("node", "found"),
    [
        ({"env": {"A": "${{ secrets.X }}"}}, True),
        ({"env": {"A": "${{ secrets['X'] }}"}}, True),
        ({"env": {"A": "${{ SECRETS.X }}"}}, True),
        ({"run": "echo '${{ toJSON(secrets) }}'"}, True),
        ({"run": "true\nsecrets"}, True),
        ([{"if": "secrets['X'] != ''"}], True),
        ({"secrets": "inherit"}, True),
        ({"env": {"A": "${{ vars.X }}", "B": "${{ runner.temp }}"}}, False),
    ],
)
def test_every_form_of_a_secret_reference_is_seen(node: object, found: bool) -> None:
    assert mentions_secrets(node) is found


def test_the_refusal_guards_every_use_of_a_secret() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "private-terms.yml").read_text(encoding="utf-8"))
    assert list(workflow["jobs"]) == ["private-terms"]
    assert not mentions_secrets({k: v for k, v in workflow.items() if k != "jobs"})
    job = workflow["jobs"]["private-terms"]
    assert not mentions_secrets({k: v for k, v in job.items() if k != "steps"})
    refusal, *later = job["steps"]
    assert set(refusal) == {"name", "id", "env", "run"}  # no `if`, no `continue-on-error`
    assert not mentions_secrets(refusal)
    readers = [step for step in later if mentions_secrets(step)]
    assert [step["name"] for step in readers] == ["Scan"]
    # With no condition of its own, a step is skipped once an earlier one has failed.
    assert "if" not in readers[0]


def test_the_type_job_checks_the_merge_checkout() -> None:
    """#446: a changed test is typed against the code it will merge into."""
    steps = jobs("ci.yml")["test-quality-types"]["steps"]
    (checkout,) = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
    assert "ref" not in checkout["with"]
    (check,) = [s for s in steps if "test_quality_types.py" in s.get("run", "")]
    assert "--head HEAD" in check["run"]
    assert list(check["env"]) == ["BASE_SHA"]
    assert "pull_request.base.sha" in check["env"]["BASE_SHA"]


def test_a_waiting_deployment_is_never_replaced() -> None:
    """#444: a rerun of an older promotion queues behind a newer one."""
    loaded = yaml.safe_load((WORKFLOWS / "deploy.yml").read_text(encoding="utf-8"))
    assert loaded["concurrency"]["queue"] == "max"
    assert loaded["concurrency"]["cancel-in-progress"] is False
