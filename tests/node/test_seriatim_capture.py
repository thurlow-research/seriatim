"""The capture tool, `seriatim_node.capture` (TD-slice-4b §2.7): CP5, over a fake host, no
probe involved. The fake host's answers hold known names, UUIDs, paths, a user name, model
names and GPU processes that are not Ollama, so the tests can show none of them survives."""

from __future__ import annotations

import copy
import io
import json
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from seriatim_node import capture
from seriatim_node.capacity import (
    Found,
    Metal,
    PsRead,
    Ran,
    RecordingHost,
    ReplayError,
    ReplayHost,
    Sysctl,
    SysctlFailed,
    SysctlMissing,
    Tree,
    load_recording,
    parse_recording,
)
from seriatim_node.capture import (
    FIRST_PID,
    SERVICE,
    check_sanitised,
    main,
    record,
    sanitise,
)
from seriatim_node.host import CGROUP_V1, NOT_FOUND
from seriatim_node.probe_raw import (
    APPS,
    INVENTORY,
    MIG_ENTRY,
    UUID_ENTRY,
    parse_apps,
    parse_inventory,
)

# The repository's, found upwards: the mutation gate runs a copy of tests/ under node/mutants/.
PYPROJECT = next(
    p / "node" / "pyproject.toml"
    for p in Path(__file__).resolve().parents
    if (p / "node" / "pyproject.toml").is_file()
)
USER = "someone"
DEVICES = 11  # past 10: the placeholders stay fixed-width and the bus ids ordered
REAL_SERVICE = "someones-ollama"


def uuid(i: int) -> str:
    return f"GPU-5f3c{i:04x}-9a1b-4c2d-8e3f-a1b2c3d4e5{i:02x}"


def bus(i: int) -> str:
    return f"00000000:{0x80 - 5 * i:02X}:00.0"  # the bus order is the reverse of the index's


MIG = "MIG-5f3c0000-9a1b-4c2d-8e3f-a1b2c3d4e5ff"
INVENTORY_OUT = "".join(
    f"{i}, {uuid(i)}, NVIDIA Secret {USER} Edition {i}, 24576, {1000 + i}, {23576 - i}, {bus(i)}\n"
    for i in range(DEVICES)
)
WIN_APPS = (
    f"{uuid(0)}, 4242, C:\\Users\\{USER}\\AppData\\Local\\Programs\\Ollama\\ollama.exe, 8200\n"
    f"{uuid(0)}, 4243, C:\\Users\\{USER}\\AppData\\Local\\Ollama\\OLLAMA_LLAMA_SERVER.EXE, [N/A]\n"
    f"{uuid(1)}, 5151, C:\\Users\\{USER}\\game.exe, [Insufficient Permissions]\n"
    f"{uuid(2)}, 5152, C:\\Users\\{USER}\\game.exe, [weird: {USER}]\n"
)
POSIX_APPS = (
    f"{uuid(0)}, 4242, /usr/local/bin/ollama, 8200\n"
    f"{uuid(0)}, 4243, /home/{USER}/.ollama/lib/ollama_llama_server, 100\n"
    f"{uuid(1)}, 6161, /home/{USER}/bin/render, 300\n"
    "\n"  # a blank line is skipped, not the end
    f"{uuid(1)}, 6162, encode, 1\n"
)
MODELS = [
    {
        "name": f"{USER}-secret-model:7b",
        "model": f"{USER}-secret-model:7b",
        "size": 5_000_000_000,
        "size_vram": 4_000_000_000,
        "digest": "0123abcd",
        "details": {"family": USER},
        "expires_at": "2026-12-07T10:00:00Z",
    },
    {"name": "other:1b", "size": 1, "size_vram": "x"},
]
SECRETS = [USER, "Secret", "Users", "home", "secret-model", "other:1b", "game", "render", "encode"]
SECRETS += [uuid(i) for i in range(DEVICES)] + [uuid(i).lower()[4:] for i in range(DEVICES)]
SECRETS += [REAL_SERVICE, "4242", "4243", "5151", "6161", "0123abcd", "AppData", MIG[4:]]


class Fake:
    """A host whose answers hold known names. `calls` records each call, with its arguments."""

    def __init__(
        self,
        platform: str = "win32",
        *,
        nvidia: bool = True,
        found: Found | None = None,
        apps: Ran | None = None,
        inventory: Ran | None = None,
    ) -> None:
        self.platform = platform
        self.nvidia = nvidia
        self.found = found or Found(REAL_SERVICE, "only match")
        windows = platform == "win32"
        self.apps = apps or Ran(0, WIN_APPS if windows else POSIX_APPS)
        self.inventory = inventory or Ran(0, INVENTORY_OUT)
        self.calls: list[tuple[str, Any]] = []
        self.runs = 0

    def which(self, name: str) -> str | None:
        self.calls.append(("which", name))
        if not self.nvidia:
            return None
        if self.platform == "win32":
            return f"C:\\Users\\{USER}\\Tools\\{name}.EXE"
        return f"/home/{USER}/bin/{name}"

    def run(self, argv: Sequence[str], timeout_s: float) -> Ran:
        self.calls.append(("run", (list(argv), timeout_s)))
        self.runs += 1
        if argv[1] == APPS[1]:
            return self.apps
        if self.runs == 4:  # attempt 2's inventory A fails, with free text
            return Ran(9, f"error for {USER}")
        return self.inventory

    def service_tree(self, service: str, timeout_s: float) -> Tree:
        self.calls.append(("service_tree", (service, timeout_s)))
        if service != REAL_SERVICE:
            return Tree(frozenset(), NOT_FOUND)
        warnings = (CGROUP_V1,) if self.platform == "linux" else ()
        return Tree(frozenset({4000, 4242, 4243}), None, warnings)

    def api_ps(self, timeout_s: float) -> PsRead:
        self.calls.append(("api_ps", timeout_s))
        return [dict(m) for m in MODELS], None

    def find_ollama_service(self, default: str) -> Found:
        self.calls.append(("find_ollama_service", default))
        return self.found

    def sysctl(self, name: str) -> Sysctl:
        self.calls.append(("sysctl", name))
        return SysctlMissing() if name == "iogpu.wired_limit_mb" else 1

    def metal(self) -> Metal | None:
        self.calls.append(("metal", None))
        return Metal(True, 100)


def run_tool(
    tmp_path: Path, host: Fake, *args: str, environ: dict[str, str] | None = None
) -> tuple[int, str, dict[str, Any] | None]:
    out = tmp_path / "capacity.json"
    stdout = io.StringIO()
    code = main(["--out", str(out), *args], host=host, environ=environ or {}, out=stdout)
    doc = json.loads(out.read_text(encoding="utf-8")) if out.exists() else None
    return code, stdout.getvalue(), doc


def kinds(host: Fake) -> list[str]:
    names = {INVENTORY[1]: "inventory", APPS[1]: "apps"}
    return [names[arg[0][1]] if kind == "run" else kind for kind, arg in host.calls]


ATTEMPT = ["inventory", "apps", "service_tree", "api_ps", "inventory"]


# --- The console script and the script of calls ---------------------------------------------------


@pytest.mark.td("CP5")
def test_the_console_script_names_main():
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert project["scripts"]["seriatim-capture"] == "seriatim_node.capture:main"


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_an_nvidia_host_records_the_lookup_and_whole_samples(tmp_path, platform):
    host = Fake(platform)
    code, _, doc = run_tool(tmp_path, host, "--attempts", "3")
    assert code == 0
    assert kinds(host) == ["which", "find_ollama_service", *ATTEMPT * 3]
    assert host.calls[1] == (
        "find_ollama_service",
        "seriatim-ollama" if platform == "win32" else "ollama.service",
    )
    tool = host.which("nvidia-smi")
    runs = [arg for kind, arg in host.calls if kind == "run"]
    assert runs[0] == ([tool, *INVENTORY[1:]], 2.0)
    assert runs[1] == ([tool, *APPS[1:]], 2.0)
    assert runs[2] == ([tool, *INVENTORY[1:]], 2.0)
    assert ("service_tree", (REAL_SERVICE, 2.0)) in host.calls
    assert ("api_ps", 2.0) in host.calls
    assert doc is not None and len(doc["attempts"]) == 3
    assert all(
        set(a) == {"inventory_a", "apps", "service_tree", "api_ps", "inventory_b"}
        for a in doc["attempts"]
    )


@pytest.mark.td("CP5")
def test_the_default_attempts_are_eight(tmp_path):
    host = Fake("linux")
    run_tool(tmp_path, host)
    assert kinds(host).count("service_tree") == 8


@pytest.mark.td("CP5")
def test_darwin_records_metal_and_four_sysctls_and_no_lookup(tmp_path):
    host = Fake("darwin")
    code, out, doc = run_tool(tmp_path, host)
    assert code == 0
    assert host.calls == [
        ("which", "nvidia-smi"),
        ("metal", None),
        ("sysctl", "hw.optional.arm64"),
        ("sysctl", "hw.memsize"),
        ("sysctl", "iogpu.wired_limit_mb"),
        ("sysctl", "kern.memorystatus_vm_pressure_level"),
    ]
    assert doc is not None
    assert doc["once"]["metal"] == {"has_unified_memory": True, "recommended_max_working_set": 100}
    assert doc["once"]["sysctl"]["iogpu.wired_limit_mb"] == {"missing": True}
    assert doc["attempts"] == []
    assert doc["settings"]["ollama_service"] == SERVICE


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_a_host_without_nvidia_smi_records_which_alone(tmp_path, platform):
    host = Fake(platform, nvidia=False)
    code, out, doc = run_tool(tmp_path, host)
    assert code == 0
    assert host.calls == [("which", "nvidia-smi")]
    assert doc == {
        "platform": platform,
        "settings": {
            "cuda_visible_devices": None,
            "cuda_device_order": None,
            "ollama_service": SERVICE,
        },
        "once": {"which": {"nvidia-smi": None}},
        "attempts": [],
    }


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_replay_serves_the_written_answers_call_for_call(tmp_path, platform):
    host = Fake(platform)
    code, _, _ = run_tool(tmp_path, host, "--attempts", "2")
    assert code == 0
    written = load_recording(tmp_path / "capacity.json")
    rec, _ = record(Fake(platform), 2, None)  # the same answers, afresh
    clean = sanitise(rec.recording(None, None, REAL_SERVICE))
    assert written == clean
    again, _ = record(ReplayHost(written), 2, None)  # the same script, replayed
    assert again.recording(None, None, SERVICE) == written


# --- Sanitising ----------------------------------------------------------------------------------


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_nothing_of_the_machine_survives(tmp_path, platform):
    environ = {
        "SERIATIM_NODE_CUDA_VISIBLE_DEVICES": f"GPU-{uuid(3)[4:].upper()},{MIG}",
        "SERIATIM_NODE_CUDA_DEVICE_ORDER": "FASTEST_FIRST",
    }
    code, out, doc = run_tool(tmp_path, Fake(platform), "--attempts", "2", environ=environ)
    assert code == 0 and doc is not None
    text = json.dumps(doc)
    for secret in SECRETS:
        assert secret.lower() not in text.lower(), secret
    printed = out.partition("\n}\n")[0].lower()  # the file as printed; the summary is the node's
    for secret in SECRETS:
        assert secret.lower() not in printed, secret
    assert check_sanitised(doc) == []
    assert doc["settings"]["cuda_device_order"] == "FASTEST_FIRST"  # a setting, kept
    warnings = [CGROUP_V1] if platform == "linux" else []
    assert all(a["service_tree"]["warnings"] == warnings for a in doc["attempts"])


@pytest.mark.td("CP5")
def test_indices_in_the_settings_are_kept(tmp_path):
    environ = {
        "SERIATIM_NODE_CUDA_VISIBLE_DEVICES": "0,10",
        "SERIATIM_NODE_CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    }
    code, _, doc = run_tool(tmp_path, Fake("linux"), "--attempts", "1", environ=environ)
    assert code == 0 and doc is not None
    assert doc["settings"]["cuda_visible_devices"] == "0,10"
    assert doc["settings"]["cuda_device_order"] == "PCI_BUS_ID"


@pytest.mark.td("CP5")
def test_uuids_names_and_bus_ids_are_consistent_placeholders(tmp_path):
    environ = {"SERIATIM_NODE_CUDA_VISIBLE_DEVICES": f"{uuid(3).upper()},{MIG},{uuid(10)}"}
    _, _, doc = run_tool(tmp_path, Fake("win32"), "--attempts", "2", environ=environ)
    assert doc is not None
    first = parse_inventory(doc["attempts"][0]["inventory_a"]["stdout"])
    assert [r.index for r in first] == list(range(DEVICES))
    assert [r.name for r in first] == [f"gpu-{i}" for i in range(DEVICES)]
    assert [r.uuid for r in first] == [
        f"GPU-00000000-0000-0000-0000-{i:012x}" for i in range(DEVICES)
    ]
    assert first[10].uuid.endswith("-00000000000a")
    assert all(UUID_ENTRY.fullmatch(r.uuid) for r in first)
    # The bus ids sort as the originals did: the reverse of the index order, here.
    order = sorted(range(DEVICES), key=lambda i: first[i].bus_id)
    assert order == sorted(range(DEVICES), key=lambda i: bus(i).lower())
    assert all(len(r.bus_id) == len("00000000:00:00.0") for r in first)
    # One map for every call and the settings.
    later = parse_inventory(doc["attempts"][1]["inventory_b"]["stdout"])
    assert later == first
    visible = doc["settings"]["cuda_visible_devices"].split(",")
    assert visible[0] == first[3].uuid and visible[2] == first[10].uuid
    assert MIG_ENTRY.fullmatch(visible[1]) and visible[1].endswith(f"{DEVICES:012x}")
    apps = parse_apps(doc["attempts"][0]["apps"]["stdout"])
    assert {a.gpu_uuid for a in apps} <= {r.uuid for r in first}
    assert [r.total_mib for r in first] == [24576] * DEVICES  # memory figures are kept
    assert [r.used_mib for r in first] == [1000 + i for i in range(DEVICES)]


@pytest.mark.td("CP5")
@pytest.mark.parametrize(
    ("platform", "ollama", "server"),
    [
        ("win32", "C:\\placeholder\\ollama.exe", "C:\\placeholder\\OLLAMA_LLAMA_SERVER.EXE"),
        ("linux", "/placeholder/ollama", "/placeholder/ollama_llama_server"),
    ],
)
def test_pids_and_process_names(tmp_path, platform, ollama, server):
    _, _, doc = run_tool(tmp_path, Fake(platform), "--attempts", "3")
    assert doc is not None
    for attempt in doc["attempts"]:
        apps = parse_apps(attempt["apps"]["stdout"])
        tree = set(attempt["service_tree"]["pids"])
        assert [a.pid for a in apps[:2]] == [FIRST_PID, FIRST_PID + 1]
        assert {a.pid for a in apps[:2]} <= tree  # tree membership survives
        assert apps[2].pid not in tree
        assert apps[0].process_name == ollama
        assert apps[1].process_name == server  # Ollama's names keep their case
        assert apps[2].process_name.endswith("proc-0")  # another program: the same everywhere
        if platform == "win32":
            assert apps[3].process_name == "C:\\placeholder\\proc-0"
            assert attempt["apps"]["stdout"].splitlines()[2].endswith("[Insufficient Permissions]")
            assert attempt["apps"]["stdout"].splitlines()[3].endswith(", [N/A]")
        else:
            assert apps[3].process_name == "proc-1"  # another program, its own; no directory added
    assert doc["once"]["which"]["nvidia-smi"] in (
        "C:\\placeholder\\nvidia-smi.exe",
        "/placeholder/nvidia-smi",
    )


@pytest.mark.td("CP5")
@pytest.mark.td("CP5")
@pytest.mark.parametrize("sep", ["\x0c", " "])
def test_a_path_holding_a_line_separator_stays_one_row(tmp_path, sep):
    apps = Ran(0, f"{uuid(1)}, 6161, /home/{USER}/a{sep}{uuid(2)}, 7, render, 300\n")
    code, _, doc = run_tool(tmp_path, Fake("linux", apps=apps), "--attempts", "1")
    assert code == 0 and doc is not None
    (row,) = parse_apps(doc["attempts"][0]["apps"]["stdout"])
    assert (row.pid, row.process_name, row.used_mib) == (FIRST_PID, "/placeholder/proc-0", 300)


def test_models_keep_only_name_size_and_size_vram(tmp_path):
    _, _, doc = run_tool(tmp_path, Fake("linux"), "--attempts", "2")
    assert doc is not None
    for attempt in doc["attempts"]:
        assert attempt["api_ps"] == {
            "models": [
                {"name": "model-0", "size": 5_000_000_000, "size_vram": 4_000_000_000},
                {"name": "model-1", "size": 1, "size_vram": None},
            ],
            "error": None,
        }


@pytest.mark.td("CP5")
def test_a_failed_runs_output_is_dropped(tmp_path):
    _, _, doc = run_tool(tmp_path, Fake("linux"), "--attempts", "2")
    assert doc is not None
    assert doc["attempts"][1]["inventory_a"] == {
        "exit_code": 9,
        "overflow": False,
        "refused": False,
        "stdout": "",
    }
    cases = (Ran(None, "x"), Ran(0, "x", overflow=True), Ran(0, "x", refused=True))
    for i, failed in enumerate(cases):
        (tmp_path / str(i)).mkdir()
        code, _, doc = run_tool(tmp_path / str(i), Fake("linux", apps=failed), "--attempts", "1")
        assert code == 0 and doc is not None and doc["attempts"][0]["apps"]["stdout"] == ""


@pytest.mark.td("CP5")
@pytest.mark.parametrize("bad", [Ran(0, "not, a, row\n"), Ran(0, f"{uuid(0)}, x, ollama, 1\n")])
def test_an_unparseable_successful_output_writes_nothing(tmp_path, capsys, bad):
    host = Fake("win32", apps=bad) if bad.stdout.startswith("GPU") else Fake("win32", inventory=bad)
    code, out, doc = run_tool(tmp_path, host, "--attempts", "1")
    assert code == 1 and doc is None and out == ""
    err = capsys.readouterr().err
    assert "attempts[0]." in err and "can't be parsed" in err and "nothing was written" in err
    assert USER not in err


# --- check_sanitised ------------------------------------------------------------------------------


@pytest.fixture
def clean(tmp_path) -> dict[str, Any]:
    environ = {"SERIATIM_NODE_CUDA_VISIBLE_DEVICES": f"{uuid(3)},{MIG}"}
    _, _, doc = run_tool(tmp_path, Fake("win32"), "--attempts", "2", environ=environ)
    assert doc is not None and check_sanitised(doc) == []
    return doc


def put_back_row(doc: dict[str, Any], call: str, old: str, new: str) -> None:
    ran = doc["attempts"][0][call]
    assert old in ran["stdout"]
    ran["stdout"] = ran["stdout"].replace(old, new, 1)


PUT_BACK = {
    "a real UUID in a row": (
        lambda d: put_back_row(
            d, "inventory_a", "GPU-00000000-0000-0000-0000-000000000000", uuid(0)
        ),
        "attempts[0].inventory_a.stdout[0].uuid",
    ),
    "a real UUID in an apps row": (
        lambda d: put_back_row(d, "apps", "GPU-00000000-0000-0000-0000-000000000001", uuid(1)),
        "attempts[0].apps.stdout[2].gpu_uuid",
    ),
    "a real UUID in the settings": (
        lambda d: d["settings"].update(cuda_visible_devices=uuid(3)),
        "settings.cuda_visible_devices",
    ),
    "a bus id": (
        lambda d: put_back_row(d, "inventory_a", "00000000:0a:00.0", bus(0)),
        "attempts[0].inventory_a.stdout[0].pci.bus_id",
    ),
    "a device name": (
        lambda d: put_back_row(d, "inventory_a", "gpu-0,", "NVIDIA Secret,"),
        "attempts[0].inventory_a.stdout[0].name",
    ),
    "a model name": (
        lambda d: d["attempts"][0]["api_ps"]["models"][0].update(name="llama3:8b"),
        "attempts[0].api_ps.models[0].name",
    ),
    "a PID": (
        lambda d: d["attempts"][1]["service_tree"].update(pids=[4242, FIRST_PID, FIRST_PID + 1]),
        "attempts[1].service_tree.pids",
    ),
    "a path directory": (
        lambda d: put_back_row(
            d, "apps", "C:\\placeholder\\ollama.exe", f"C:\\Users\\{USER}\\ollama.exe"
        ),
        "attempts[0].apps.stdout[0].process_name",
    ),
    "a basename": (
        lambda d: put_back_row(d, "apps", "proc-0", "game.exe"),
        "attempts[0].apps.stdout[2].process_name",
    ),
    "a failed run's stdout": (
        lambda d: d["attempts"][1]["inventory_a"].update(stdout=f"error for {USER}"),
        "attempts[1].inventory_a.stdout",
    ),
    "the settings' service": (
        lambda d: d["settings"].update(ollama_service=REAL_SERVICE),
        "settings.ollama_service",
    ),
    "the lookup's service": (
        lambda d: d["once"]["find_ollama_service"].update(service=REAL_SERVICE),
        "once.find_ollama_service.service",
    ),
    "a key outside the shape": (
        lambda d: d["attempts"][0]["api_ps"]["models"][0].update(digest="0123abcd"),
        "attempts[0].api_ps.models[0].digest",
    ),
    "a top-level key": (lambda d: d.update(hostname="x"), "recording.hostname"),
    "the which path": (
        lambda d: d["once"]["which"].update({"nvidia-smi": f"C:\\Users\\{USER}\\nvidia-smi.exe"}),
        "once.which.nvidia-smi",
    ),
}


@pytest.mark.td("CP5")
@pytest.mark.parametrize("form", sorted(PUT_BACK))
def test_each_unsanitised_form_is_one_problem_naming_its_field(clean, form):
    edit, field = PUT_BACK[form]
    edit(clean)
    problems = check_sanitised(clean)
    assert len(problems) == 1, problems
    assert problems[0].startswith(field + ":"), problems


@pytest.mark.parametrize(
    ("edit", "field"),
    [
        (lambda d: d.update(platform="Linux 7"), "platform"),
        (lambda d: d["settings"].update(cuda_device_order="FASTEST"), "settings.cuda_device_order"),
        (lambda d: d["settings"].pop("cuda_device_order"), "settings.cuda_device_order"),
        (lambda d: d.update(attempts={}), "attempts"),
        (lambda d: d["attempts"].append([]), "attempts[2]"),
        (lambda d: d["attempts"][0]["apps"].update(stdout=1), "attempts[0].apps.stdout"),
        (lambda d: d["attempts"][0]["apps"].update(stdout="x"), "attempts[0].apps.stdout"),
        (
            lambda d: put_back_row(d, "apps", "[Insufficient Permissions]", f"[for {USER}: x]"),
            "attempts[0].apps.stdout[2].used_memory",
        ),
        (
            lambda d: d["attempts"][0]["service_tree"].update(error="secret"),
            "attempts[0].service_tree.error",
        ),
        (
            lambda d: d["attempts"][0]["service_tree"].update(warnings=["x"]),
            "attempts[0].service_tree.warnings",
        ),
        (
            lambda d: d["attempts"][0]["service_tree"].update(pids=["101"]),
            "attempts[0].service_tree.pids",
        ),
        (lambda d: d["attempts"][0]["api_ps"].update(error="secret"), "attempts[0].api_ps.error"),
        (
            lambda d: d["attempts"][0]["api_ps"]["models"][0].update(size="5 GB"),
            "attempts[0].api_ps.models[0].size",
        ),
        (lambda d: d["once"]["which"].update({"Nvidia Smi": None}), "once.which"),
        (lambda d: d["once"].update(sysctl={"Hw Memsize": 1}), "once.sysctl"),
        (lambda d: d["once"].update(sysctl={"hw.memsize": "1"}), "once.sysctl.hw.memsize"),
        (
            lambda d: d["once"].update(sysctl={"hw.memsize": {"missing": 1}}),
            "once.sysctl.hw.memsize",
        ),
        (
            lambda d: d["once"].update(sysctl={"hw.memsize": {"failed": 1.0}}),
            "once.sysctl.hw.memsize",
        ),
        (
            lambda d: d["once"].update(
                metal={"has_unified_memory": 1, "recommended_max_working_set": 1}
            ),
            "once.metal",
        ),
        (
            lambda d: d["once"]["find_ollama_service"].update(reason="x"),
            "once.find_ollama_service.reason",
        ),
        (lambda d: d.update(once=[]), "once"),
        (lambda d: d["attempts"][0]["apps"].update(overflow=True), "attempts[0].apps.stdout"),
        (lambda d: d["attempts"][0]["apps"].update(refused=True), "attempts[0].apps.stdout"),
        # Five PIDs, 101 to 105: one past the next placeholder leaves a gap.
        (
            lambda d: d["attempts"][0]["service_tree"]["pids"].append(FIRST_PID + 6),
            "attempts[0].service_tree.pids",
        ),
    ],
)
def test_other_forms_the_check_refuses(clean, edit, field):
    edit(clean)
    problems = check_sanitised(clean)
    assert problems and problems[0].startswith(field), problems


@pytest.mark.td("CP5")
@pytest.mark.parametrize(
    ("edit", "field"),
    [
        (
            lambda d: d["attempts"][0]["api_ps"].update(models={"name": f"{USER}-model"}),
            "attempts[0].api_ps.models",
        ),
        (lambda d: d["once"].update(which=[f"/home/{USER}/nvidia-smi"]), "once.which"),
        (lambda d: d["once"].update(which=f"/home/{USER}/nvidia-smi"), "once.which"),
        (lambda d: d["once"].update(sysctl=[f"/home/{USER}"]), "once.sysctl"),
        (lambda d: d.update(platform=f"{USER}workstation"), "platform"),
        (lambda d: d["once"]["which"].update({f"{USER}box": None}), "once.which"),
        (lambda d: d["once"].update(sysctl={"hw.model": 1}), "once.sysctl"),
        (lambda d: d["attempts"][1]["apps"].update(exit_code=False), "attempts[1].apps.exit_code"),
    ],
)
def test_a_field_of_another_type_or_name_is_a_problem(clean, edit, field):
    edit(clean)
    problems = check_sanitised(clean)
    assert problems and problems[0].startswith(field), problems


@pytest.mark.td("CP5")
@pytest.mark.parametrize("flag", ["overflow", "refused"])
@pytest.mark.parametrize("value", [f"C:\\Users\\{USER}\\secret", {"x": USER}])
@pytest.mark.parametrize("run", [(0, "apps"), (1, "inventory_a")])  # exit 0; exit 9
def test_a_flag_that_is_not_a_boolean_is_one_problem(clean, flag, value, run):
    i, call = run
    ran = clean["attempts"][i][call]
    ran.update({"stdout": "", flag: value})  # every idle GPU's apps run has no output
    assert check_sanitised(clean) == [f"attempts[{i}].{call}.{flag}: not a boolean"]


@pytest.mark.td("CP5")
@pytest.mark.parametrize("pids", [101, "101"], ids=["an integer", "a string"])
def test_pids_that_are_not_a_list_are_one_problem(clean, pids):
    clean["attempts"][0]["service_tree"]["pids"] = pids
    assert check_sanitised(clean) == ["attempts[0].service_tree.pids: not a list of integers"]


@pytest.mark.td("CP5")
@pytest.mark.parametrize("visible", [0, 1, False, []])
def test_visible_devices_that_are_not_a_string_or_null_are_one_problem(clean, visible):
    clean["settings"]["cuda_visible_devices"] = visible
    assert check_sanitised(clean) == ["settings.cuda_visible_devices: not a string or null"]


def at(path: tuple[str | int, ...]) -> str:
    """`path` as the check names it: `attempts[0].apps.stdout`."""
    return "".join(f"[{k}]" if isinstance(k, int) else f".{k}" for k in path).lstrip(".")


# Every field `parse_recording` reads a type of, and the field the check names; an element of
# a list is named by its list, as both functions name it.
TYPED = [
    (("platform",), "platform"),
    (("settings",), "settings"),
    (("settings", "cuda_visible_devices"), "settings.cuda_visible_devices"),
    (("settings", "cuda_device_order"), "settings.cuda_device_order"),
    (("settings", "ollama_service"), "settings.ollama_service"),
    (("once",), "once"),
    (("once", "which"), "once.which"),
    (("once", "which", "nvidia-smi"), "once.which.nvidia-smi"),
    (("once", "sysctl"), "once.sysctl"),
    (("once", "sysctl", "hw.memsize"), "once.sysctl.hw.memsize"),
    (("once", "metal"), "once.metal"),
    (("once", "metal", "has_unified_memory"), "once.metal.has_unified_memory"),
    (
        ("once", "metal", "recommended_max_working_set"),
        "once.metal.recommended_max_working_set",
    ),
    (("once", "find_ollama_service"), "once.find_ollama_service"),
    (("once", "find_ollama_service", "service"), "once.find_ollama_service.service"),
    (("once", "find_ollama_service", "reason"), "once.find_ollama_service.reason"),
    (("attempts",), "attempts"),
    (("attempts", 0), "attempts[0]"),
    (("attempts", 0, "service_tree"), "attempts[0].service_tree"),
    (("attempts", 0, "service_tree", "pids"), "attempts[0].service_tree.pids"),
    (("attempts", 0, "service_tree", "pids", 0), "attempts[0].service_tree.pids"),
    (("attempts", 0, "service_tree", "error"), "attempts[0].service_tree.error"),
    (("attempts", 0, "service_tree", "warnings"), "attempts[0].service_tree.warnings"),
    (("attempts", 0, "service_tree", "warnings", 0), "attempts[0].service_tree.warnings"),
    (("attempts", 0, "api_ps"), "attempts[0].api_ps"),
    (("attempts", 0, "api_ps", "models"), "attempts[0].api_ps.models"),
    (("attempts", 0, "api_ps", "models", 0), "attempts[0].api_ps.models[0]"),
    (("attempts", 0, "api_ps", "error"), "attempts[0].api_ps.error"),
] + [
    ((*run, *key), at((*run, *key)))
    for run in (("attempts", 0, "apps"), ("attempts", 1, "inventory_a"))  # exit 0; exit 9
    for key in ((), ("exit_code",), ("stdout",), ("overflow",), ("refused",))
]
VALUES = ["x", 0, 1, -1, 1.5, True, False, None, [], [1], ["x"], {}, {"x": 1}]


@pytest.mark.td("CP5")
@pytest.mark.parametrize(("path", "field"), TYPED, ids=[f for _, f in TYPED])
def test_the_check_refuses_every_type_the_loader_refuses(clean, path, field):
    clean["once"]["sysctl"] = {"hw.memsize": 1}
    clean["once"]["metal"] = {"has_unified_memory": True, "recommended_max_working_set": 1}
    clean["attempts"][0]["service_tree"]["warnings"] = [CGROUP_V1]
    assert check_sanitised(clean) == [] and parse_recording(clean)
    *parent, last = path
    for value in VALUES:
        doc = copy.deepcopy(clean)
        holder = doc
        for k in parent:
            holder = holder[k]
        holder[last] = value
        try:
            parse_recording(doc)
        except ReplayError:
            problems = check_sanitised(doc)
            assert any(p.startswith(field) for p in problems), (field, value, problems)


@pytest.mark.td("CP5")
def test_a_size_that_is_a_boolean_or_not_finite_is_null_and_refused(tmp_path, clean):
    host = Fake("linux")
    sizes = [True, False, float("nan"), float("inf"), float("-inf"), 1.5, 7]
    models = [{"name": f"m{n}", "size": v, "size_vram": v} for n, v in enumerate(sizes)]
    host.api_ps = lambda timeout_s: ([dict(m) for m in models], None)  # type: ignore[method-assign]
    code, _, doc = run_tool(tmp_path, host, "--attempts", "1")
    assert code == 0 and doc is not None
    kept = [(m["size"], m["size_vram"]) for m in doc["attempts"][0]["api_ps"]["models"]]
    assert kept == [(None, None)] * 5 + [(1.5, 1.5), (7, 7)]
    for v in sizes[:5]:
        doc = copy.deepcopy(clean)
        doc["attempts"][0]["api_ps"]["models"][0]["size_vram"] = v
        assert check_sanitised(doc) == [
            "attempts[0].api_ps.models[0].size_vram: not a number or null"
        ], v


def test_the_checks_accepted_forms(clean):
    clean["attempts"][0]["api_ps"] = {"models": None, "error": "ollama answered 503"}
    clean["attempts"][1]["service_tree"] = {
        "pids": [],
        "error": "Ollama service not found",
        "warnings": ["cgroup v1: re-parented runners are not found"],
    }
    clean["attempts"][1]["api_ps"]["models"] = [{"name": "model-0"}]  # sizes may be absent
    clean["once"]["sysctl"] = {
        "hw.memsize": 1,
        "iogpu.wired_limit_mb": {"missing": True},
        "kern.memorystatus_vm_pressure_level": {"failed": True},
    }
    clean["once"]["metal"] = None
    clean["settings"]["cuda_visible_devices"] = "0,10"
    clean["settings"]["cuda_device_order"] = "PCI_BUS_ID"
    assert check_sanitised(clean) == []
    clean["settings"]["cuda_visible_devices"] = "-1"
    assert check_sanitised(clean) == []
    assert "recording: not an object" in check_sanitised([])


@pytest.mark.td("CP5")
def test_a_sanitiser_that_misses_a_form_writes_nothing(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(capture._Maps, "model", lambda self, original: original)
    code, out, doc = run_tool(tmp_path, Fake("linux"), "--attempts", "1")
    assert code == 1 and doc is None and out == ""
    assert list(tmp_path.iterdir()) == []
    err = capsys.readouterr().err
    assert "not sanitised: attempts[0].api_ps.models[0].name" in err
    assert "nothing was written" in err


# --- The lookup's use -----------------------------------------------------------------------------


@pytest.mark.td("CP5")
def test_with_service_no_lookup_is_made_and_its_tree_is_read(tmp_path):
    host = Fake("linux")
    code, out, doc = run_tool(tmp_path, host, "--attempts", "2", "--service", REAL_SERVICE)
    assert code == 0
    assert "find_ollama_service" not in kinds(host)
    assert [a for k, a in host.calls if k == "service_tree"] == [(REAL_SERVICE, 2.0)] * 2
    assert doc is not None and doc["settings"]["ollama_service"] == SERVICE
    assert "find_ollama_service" not in doc["once"]
    assert summary_of(tmp_path, out, doc) == [
        "platform: linux",
        f"devices: {INVENTORY_OUT.count(chr(10))} (nvidia-smi's inventory)",
    ]  # no lookup was made, so no lookup line


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("reason", ["default", "only match"])
def test_without_service_one_lookup_names_the_tree_read(tmp_path, platform, reason):
    host = Fake(platform, found=Found(REAL_SERVICE, reason))  # type: ignore[arg-type]
    code, out, doc = run_tool(tmp_path, host, "--attempts", "2")
    assert code == 0
    assert kinds(host)[:2] == ["which", "find_ollama_service"]
    assert kinds(host).count("find_ollama_service") == 1
    assert [a for k, a in host.calls if k == "service_tree"] == [(REAL_SERVICE, 2.0)] * 2
    assert doc is not None
    assert doc["once"]["find_ollama_service"] == {"service": SERVICE, "reason": reason}
    assert f"service lookup: {reason}: {REAL_SERVICE}" in out


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
@pytest.mark.parametrize("reason", ["no match", "several match"])
def test_not_found_reads_the_defaults_tree(tmp_path, platform, reason):
    host = Fake(platform, found=Found(None, reason))  # type: ignore[arg-type]
    code, out, doc = run_tool(tmp_path, host, "--attempts", "2")
    assert code == 0
    default = "seriatim-ollama" if platform == "win32" else "ollama.service"
    assert [a for k, a in host.calls if k == "service_tree"] == [(default, 2.0)] * 2
    assert doc is not None
    assert doc["once"]["find_ollama_service"] == {"service": None, "reason": reason}
    assert all(
        a["service_tree"] == {"pids": [], "error": NOT_FOUND, "warnings": []}
        for a in doc["attempts"]
    )
    assert (
        f"service lookup: {reason}: the default's tree was read; name the service with --service"
    ) in summary_of(tmp_path, out, doc)
    # No service is named, though the fake's own service exists.
    assert REAL_SERVICE not in out and default not in out.partition("\n}\n")[2]


# --- The summary, the settings, the arguments ----------------------------------------------------


def summary_of(tmp_path: Path, out: str, doc: dict[str, Any] | None) -> list[str]:
    """The summary's lines: what follows the printed file, less the `written:` line."""
    text, _, rest = out.partition("\n}\n")
    assert json.loads(text + "\n}") == doc  # the file, printed first
    *lines, written = rest.splitlines()
    assert written == f"written: {(tmp_path / 'capacity.json').resolve()}"
    return lines


TWO_DEVICES = "".join(INVENTORY_OUT.splitlines(keepends=True)[:2])


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_the_summary_of_nvidia_with_two_devices(tmp_path, platform):
    host = Fake(platform, inventory=Ran(0, TWO_DEVICES))
    code, out, doc = run_tool(tmp_path, host, "--attempts", "1")
    assert code == 0
    assert summary_of(tmp_path, out, doc) == [
        f"platform: {platform}",
        "devices: 2 (nvidia-smi's inventory)",
        f"service lookup: only match: {REAL_SERVICE}",
    ]
    # Printed on the node only: the real service is in the summary and nowhere in the file.
    assert REAL_SERVICE not in (tmp_path / "capacity.json").read_text(encoding="utf-8")


@pytest.mark.td("CP5")
@pytest.mark.parametrize(
    ("inventory", "says"),
    [
        (Ran(9, "free text"), "exit 9"),
        (Ran(None, ""), "timed out"),
        (Ran(None, "", refused=True), "refused: an abandoned command is still running"),
        (Ran(0, "", overflow=True), "its output passed the cap"),
        (Ran(None, "", overflow=True), "its output passed the cap"),  # the child not reaped
    ],
)
def test_the_summary_of_an_inventory_that_failed(tmp_path, inventory, says):
    code, out, doc = run_tool(tmp_path, Fake("linux", inventory=inventory), "--attempts", "1")
    assert code == 0
    assert summary_of(tmp_path, out, doc) == [
        "platform: linux",
        f"devices: nvidia-smi found but its inventory failed ({says})",
        f"service lookup: only match: {REAL_SERVICE}",
    ]


@pytest.mark.td("CP5")
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_the_summary_without_nvidia_smi(tmp_path, platform):
    code, out, doc = run_tool(tmp_path, Fake(platform, nvidia=False))
    assert code == 0
    assert summary_of(tmp_path, out, doc) == [
        f"platform: {platform}",
        "devices: no supported GPU tool found (no nvidia-smi on PATH)",
    ]  # no lookup was made, so no lookup line


@pytest.mark.td("CP5")
def test_the_summary_on_darwin(tmp_path):
    code, out, doc = run_tool(tmp_path, Fake("darwin"))
    assert code == 0
    assert summary_of(tmp_path, out, doc) == [
        "platform: darwin",
        "Metal: readable, unified memory: yes",
        "hw.optional.arm64: 1",
        "iogpu.wired_limit_mb: missing",
    ]  # and no lookup line


def test_the_summary_on_darwin_when_metal_or_a_sysctl_fails(tmp_path):
    host = Fake("darwin")
    host.metal = lambda: None  # type: ignore[method-assign]
    host.sysctl = lambda name: SysctlFailed() if "arm64" in name else 2048  # type: ignore[method-assign]
    code, out, doc = run_tool(tmp_path, host)
    assert code == 0
    assert summary_of(tmp_path, out, doc) == [
        "platform: darwin",
        "Metal: not readable",
        "hw.optional.arm64: not readable",
        "iogpu.wired_limit_mb: 2048",
    ]
    host = Fake("darwin")
    host.metal = lambda: Metal(False, 1)  # type: ignore[method-assign]
    _, out, doc = run_tool(tmp_path, host)
    assert "Metal: readable, unified memory: no" in summary_of(tmp_path, out, doc)


@pytest.mark.parametrize(
    ("environ", "says"),
    [
        ({"SERIATIM_NODE_CUDA_DEVICE_ORDER": "fastest"}, "SERIATIM_NODE_CUDA_DEVICE_ORDER"),
        ({"SERIATIM_NODE_CUDA_VISIBLE_DEVICES": "0"}, "SERIATIM_NODE_CUDA_VISIBLE_DEVICES"),
        ({"SERIATIM_NODE_CUDA_VISIBLE_DEVICES": "GPU-1"}, "SERIATIM_NODE_CUDA_VISIBLE_DEVICES"),
    ],
)
def test_a_bad_setting_stops_the_tool(tmp_path, capsys, environ, says):
    host = Fake("linux")
    code, _, doc = run_tool(tmp_path, host, environ=environ)
    assert code == 2 and doc is None and host.calls == []
    assert capsys.readouterr().err.startswith(f"seriatim-capture: {says}: ")


def test_a_bad_service_stops_the_tool(tmp_path, capsys):
    code, _, doc = run_tool(tmp_path, Fake("linux"), "--service=-x")
    assert code == 2 and doc is None
    assert "--service: must not begin with '-'" in capsys.readouterr().err


@pytest.mark.parametrize("attempts", ["0", "33", "x"])
def test_attempts_must_be_one_to_thirty_two(tmp_path, attempts):
    with pytest.raises(SystemExit) as e:
        run_tool(tmp_path, Fake("linux"), "--attempts", attempts)
    assert e.value.code == 2


def test_the_bounds_of_attempts_are_allowed(tmp_path):
    assert run_tool(tmp_path, Fake("linux"), "--attempts", "1")[0] == 0
    host = Fake("linux")
    assert run_tool(tmp_path, host, "--attempts", "32")[0] == 0
    assert kinds(host).count("api_ps") == 32


def test_a_file_that_cant_be_written_is_an_error(tmp_path, capsys):
    stdout = io.StringIO()
    target = tmp_path / "missing" / "capacity.json"
    code = main(["--out", str(target)], host=Fake("linux", nvidia=False), environ={}, out=stdout)
    assert code == 1 and stdout.getvalue() == ""
    assert "cannot write" in capsys.readouterr().err


@pytest.mark.td("CP5")
def test_a_failed_rename_leaves_no_file_and_a_planted_name_is_not_followed(
    tmp_path, capsys, monkeypatch
):
    planted = tmp_path / "capacity.json.tmp"  # the old fixed name: never opened now
    planted.write_text("victim", encoding="utf-8")

    def refuse(src: object, dst: object) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(capture.os, "replace", refuse)
    code, out, doc = run_tool(tmp_path, Fake("linux", nvidia=False))
    assert code == 1 and doc is None and out == ""
    assert list(tmp_path.iterdir()) == [planted] and planted.read_text(encoding="utf-8") == "victim"
    assert "cannot write" in capsys.readouterr().err


@pytest.mark.td("CP5")
@pytest.mark.parametrize(
    "url", ["http://[::1", "http://192.0.2.1:1", "http://127.0.0.1", "ftp://x"]
)
def test_a_bad_ollama_url_stops_the_tool_without_echoing_it(tmp_path, capsys, url):
    host = Fake("linux")
    code, _, doc = run_tool(tmp_path, host, environ={"SERIATIM_NODE_OLLAMA_URL": url})
    assert code == 2 and doc is None and host.calls == []
    err = capsys.readouterr().err
    assert err.startswith("seriatim-capture: SERIATIM_NODE_OLLAMA_URL: ") and url not in err
    assert "Traceback" not in err


@pytest.mark.td("CP5")
def test_the_url_is_resolved_as_the_sidecar_resolves_it(tmp_path, monkeypatch):
    made: list[str] = []

    class Real(Fake):
        def __init__(self, url: str, **kw: Any) -> None:
            made.append(url)
            super().__init__("linux", nvidia=False)

    monkeypatch.setattr("seriatim_node.host.RealHost", Real)
    config = tmp_path / "node.toml"
    config.write_text('ollama_url = "http://[::1]:2"\n', encoding="utf-8")
    environ = {"SERIATIM_NODE_CONFIG": str(config)}
    assert main(["--out", str(tmp_path / "c.json")], environ=environ, out=io.StringIO()) == 0
    environ["SERIATIM_NODE_OLLAMA_URL"] = "http://127.0.0.1:3"  # the environment wins
    assert main(["--out", str(tmp_path / "c.json")], environ=environ, out=io.StringIO()) == 0
    assert made == ["http://[::1]:2", "http://127.0.0.1:3"]
    unreadable = {"SERIATIM_NODE_CONFIG": str(tmp_path / "missing.toml")}
    assert main(["--out", str(tmp_path / "c.json")], environ=unreadable, out=io.StringIO()) == 2


@pytest.mark.td("CP5")
@pytest.mark.parametrize("text", [None, "ollama_url = \n", 'hostname = "x"\n'])
def test_a_config_file_that_cant_be_read_is_named_without_its_path(tmp_path, capsys, text):
    config = tmp_path / f"{USER}-node.toml"  # missing, not valid TOML, an unknown key
    if text is not None:
        config.write_text(text, encoding="utf-8")
    host = Fake("linux")
    code, _, doc = run_tool(tmp_path, host, environ={"SERIATIM_NODE_CONFIG": str(config)})
    assert code == 2 and doc is None and host.calls == []
    err = capsys.readouterr().err
    assert err == (
        "seriatim-capture: SERIATIM_NODE_CONFIG: the file can't be read, is not valid TOML"
        " or has an unknown key\n"
    )
    assert USER not in err and str(tmp_path) not in err


@pytest.mark.td("CP5")
def test_a_which_basename_the_recording_cant_hold_says_why(tmp_path, capsys):
    host = Fake("win32")
    host.which = lambda name: f"C:\\Users\\{USER}\\Tools\\{name}.cmd"  # type: ignore[method-assign]
    code, out, doc = run_tool(tmp_path, host, "--attempts", "1")
    assert code == 1 and doc is None and out == ""
    assert list(tmp_path.iterdir()) == []
    err = capsys.readouterr().err
    assert err == (
        "seriatim-capture: nvidia-smi was found as nvidia-smi.cmd, which the recording can't"
        " hold (nvidia-smi or nvidia-smi.exe); nothing was written\n"
    )


def test_without_a_host_the_real_one_is_used(tmp_path, monkeypatch):
    made: list[tuple[str, object]] = []

    class Real(Fake):
        def __init__(self, url: str, **kw: Any) -> None:
            made.append((url, kw.get("environ")))
            super().__init__("linux", nvidia=False)

    monkeypatch.setattr("seriatim_node.host.RealHost", Real)
    out = io.StringIO()
    environ = {"SERIATIM_NODE_OLLAMA_URL": "http://127.0.0.1:1"}
    assert main(["--out", str(tmp_path / "c.json")], environ=environ, out=out) == 0
    assert main(["--out", str(tmp_path / "d.json")], environ={}, out=out) == 0
    assert made == [("http://127.0.0.1:1", environ), ("http://127.0.0.1:11435", {})]


def test_out_is_required(tmp_path):
    with pytest.raises(SystemExit) as e:
        main([], host=Fake("linux"), environ={}, out=io.StringIO())
    assert e.value.code == 2


def test_a_recording_host_left_mid_attempt_is_refused():
    rec = RecordingHost(Fake("linux"))
    rec.run(INVENTORY, 2)
    with pytest.raises(Exception, match="incomplete"):
        rec.recording(None, None, "s")
