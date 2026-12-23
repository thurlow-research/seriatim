"""Where CI's jobs run (SPEC §7.9): Linux jobs on the single-use VMs the variable names."""

from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).parents[2]
WORKFLOWS = ROOT / ".github/workflows"
VM = "${{ vars.ENGSYS_VM_LABEL || 'ubuntu-latest' }}"
MATRIX = (
    "${{ matrix.os == 'ubuntu-latest' && (vars.ENGSYS_VM_LABEL || 'ubuntu-latest') || matrix.os }}"
)
# release.yml stays hosted: installers refuse an attestation from a self-hosted runner
# (REQ-68a). deploy.yml runs on the deployment hosts' own runners (§7.8).
ELSEWHERE = {"release.yml", "deploy.yml"}


def jobs(name: str) -> dict[str, dict]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]


ROUTED = [
    (path.name, job)
    for path in sorted(WORKFLOWS.glob("*.yml"))
    if path.name not in ELSEWHERE
    for job in jobs(path.name)
]


@pytest.mark.parametrize(("workflow", "name"), ROUTED)
def test_a_linux_job_runs_on_the_vm_label_with_a_time_limit(workflow: str, name: str) -> None:
    job = jobs(workflow)[name]
    systems = job.get("strategy", {}).get("matrix", {}).get("os")
    assert job["runs-on"] == (MATRIX if systems else VM)
    assert 0 < job["timeout-minutes"] < 350  # a VM lives 360 minutes, waiting included


def test_release_jobs_stay_on_github_hosted_runners() -> None:
    assert {job["runs-on"] for job in jobs("release.yml").values()} == {"ubuntu-latest"}


@pytest.mark.parametrize(
    ("workflow", "name", "packages"),
    [
        ("ci.yml", "test", {"docker-compose-v2", "shellcheck"}),
        ("ci.yml", "coverage", {"docker-compose-v2", "shellcheck"}),
        ("ci.yml", "test-quality-types", {"docker-compose-v2", "shellcheck"}),
        ("ci.yml", "ppe", {"docker-compose-v2", "zstd"}),
        ("ci.yml", "td-test-ids", {"gh"}),
        ("ppe-mirror.yml", "mirror", {"skopeo"}),
    ],
)
def test_a_job_installs_what_the_vm_image_lacks_before_its_other_steps(
    workflow: str, name: str, packages: set[str]
) -> None:
    step = jobs(workflow)[name]["steps"][0]
    hosted_has_them = "runner.environment == 'self-hosted'"
    linux = "runner.os == 'Linux' && " if name == "test" else ""  # the other legs have neither
    assert step["if"] == linux + hosted_has_them
    assert packages <= set(step["run"].split())
