"""The sidecar's state, Ollama, capacity and residency gauges (SPEC REQ-67; TD-slice-4d §2.3,
§2.4): MX7, and the gauges' parts of MN6, MN10 and MN14."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from harness import (
    FakeOllama,
    Hold,
    Sidecar,
    ready_gate,
    sampler_for,
    status,
    wait_for,
)

from seriatim_node import metrics

Start = Callable[..., Sidecar]
VERSION = status(200, b'{"version":"0.21.0"}')


def ps(*models: dict[str, object]) -> Any:
    return status(200, json.dumps({"models": list(models)}).encode())


def rows(text: str) -> dict[str, str]:
    """Each sample line's series and value."""
    out = {}
    for line in text.splitlines():
        if not line.startswith("#"):
            series, _, value = line.rpartition(" ")
            out[series.removeprefix(metrics.PREFIX)] = value
    return out


def rendered(app: Any) -> dict[str, str]:
    return rows(app.metrics.render(app.sources.gauges()).decode())


def file_rows(directory: Path) -> dict[str, str]:
    path = directory / metrics.NAME
    return rows(path.read_text(encoding="utf-8")) if path.exists() else {}


def started(sidecar: Start, fake: FakeOllama, directory: Path, **kw: Any) -> Sidecar:
    return sidecar(fake.url, gate=ready_gate()[0], metrics_textfile_dir=directory, **kw)


@pytest.mark.td("MN14")
def test_the_state_and_the_loaded_models(
    fake_ollama: FakeOllama, sidecar: Start, tmp_path: Path
) -> None:
    fake_ollama.script("GET", "/api/version", VERSION)
    model = {"name": "Llama3", "size": 10, "size_vram": 8, "context_length": 4096}
    fake_ollama.script("GET", "/api/ps", ps(model))
    sc = started(sidecar, fake_ollama, tmp_path)
    wait_for(lambda: 'model_resident{model="llama3:latest"}' in rendered(sc.app))
    wait_for(lambda: "capacity_measured_timestamp_seconds" in rendered(sc.app))
    got = rendered(sc.app)
    assert got['slots{state="free"}'] == "1"
    assert got['slots{state="held"}'] == "0"
    assert got["starting"] == "0"
    assert got["admin_offline"] == "0"
    assert got['exposure{state="local_only"}'] == "1"
    assert got["ollama_reachable"] == "1"
    assert got['model_resident_bytes{model="llama3:latest"}'] == "8"
    assert got['model_size_bytes{model="llama3:latest"}'] == "10"
    assert got['model_context_length{model="llama3:latest"}'] == "4096"
    assert got["model_residents_unlabelled"] == "0"
    assert got['capacity_source{source="none"}'] == "1"


@pytest.mark.td("MX7")
def test_a_null_capacity_figure_and_a_failed_ps_are_left_out(
    fake_ollama: FakeOllama, sidecar: Start, tmp_path: Path
) -> None:
    fake_ollama.script("GET", "/api/version", VERSION)
    fake_ollama.script("GET", "/api/ps", status(500))
    sc = started(sidecar, fake_ollama, tmp_path)
    wait_for(lambda: "ollama_reachable" in rendered(sc.app))
    wait_for(lambda: "capacity_measured_timestamp_seconds" in rendered(sc.app))
    got = rendered(sc.app)
    assert got["ollama_reachable"] == "1"
    assert "capacity_usable_bytes" not in got
    assert not [series for series in got if series.startswith("model_resident")]


def test_a_refresh_that_raises_drops_the_last_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    async def answers(*_: object) -> Any:
        return (httpx.Response(200, content=b'{"version":"0.21.0"}'), None), (
            httpx.Response(200, content=b'{"models":[{"name":"llama3"}]}'),
            None,
        )

    async def raises(*_: object) -> Any:
        raise RuntimeError("adapter")

    nothing: Any = None
    idle: Any = SimpleNamespace(
        slots=lambda: [], starting=lambda: False, offline=False, current=lambda: "local_only",
        last=lambda: None,
    )  # fmt: skip
    sources = metrics.Sources(idle, idle, idle, idle, nothing, 1.0, nothing)

    def got() -> dict[str, str]:
        return rows(metrics.node_registry("v").render(sources.gauges()).decode())

    monkeypatch.setattr("seriatim_node.status.read_ollama", answers)
    anyio.run(sources.read_ollama)
    assert got()["ollama_reachable"] == "1"
    assert got()['model_resident{model="llama3:latest"}'] == "1"

    monkeypatch.setattr("seriatim_node.status.read_ollama", raises)
    with pytest.raises(RuntimeError):
        anyio.run(sources.read_ollama)
    assert got()["ollama_reachable"] == "0"
    assert not [series for series in got() if series.startswith("model_resident")]


def test_the_devices_figures() -> None:
    device = {"index": 0, "total_bytes": 24, "free_bytes": 20, "usable_bytes": None}
    report = {
        "source": "nvidia-smi",
        "usable_bytes": 20,
        "devices": [device],
        "measured_at": "2026-01-01T00:00:00.500Z",
    }
    got = rows(metrics.node_registry("v").render(metrics.capacity_gauges(report)).decode())
    assert got["capacity_usable_bytes"] == "20"
    assert got["capacity_measured_timestamp_seconds"] == "1767225600.5"
    assert got['device_memory_bytes{index="0",kind="total"}'] == "24"
    assert got['device_memory_bytes{index="0",kind="free"}'] == "20"
    assert 'device_memory_bytes{index="0",kind="usable"}' not in got


@pytest.mark.td("MN6")
@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("Llama3", "llama3:latest"),
        ("registry.ollama.ai/library/llama3:latest", "llama3:latest"),
        ("host.example:5000/library/model", "model:latest"),
        ("host.example/team/model:v1.2", "team/model:v1.2"),
        ("/team/model", "other"),
        ("host/registry.ollama.ai/model", "other"),
        ("a/b/c/d", "other"),
        ("registry.ollama.ai/extra/team/model", "other"),
        ("registry.ollama.ai/library/team/model", "other"),
        ("registry.ollama.ai/llama3", "other"),
        ("REGISTRY.OLLAMA.AI/Library/Llama3", "llama3:latest"),
        ("library/library/llama3", "llama3:latest"),
        ("bad host/team/model", "other"),
        ("model name", "other"),
        ("model\n", "other"),
        ("m" * 257, "other"),
        ("", "other"),
    ],
)
def test_the_model_label(name: str, label: str) -> None:
    assert metrics.model_label(name) == label


@pytest.mark.td("MN14")
def test_residency_never_sums_two_models_and_is_bounded() -> None:
    entries: list[dict[str, object]] = [
        {"name": "one.example/team/same", "size": 1},
        {"name": "two.example/team/same", "size": 2},
        {"name": "not a name"},
        {"size": 3},
        {"name": "odd", "size": True, "size_vram": -1, "context_length": 10**400},
    ]
    render = metrics.node_registry("v").render
    got = rows(render(metrics.residency_gauges(entries)).decode())
    assert got["model_residents_unlabelled"] == "4"
    assert [s for s in got if s.startswith("model_") and "{" in s] == [
        'model_resident{model="odd:latest"}'
    ]
    many: list[dict[str, object]] = [{"name": f"m{i:03}"} for i in range(258)]
    got = rows(render(metrics.residency_gauges(many)).decode())
    assert got["model_residents_unlabelled"] == "2"
    assert 'model_resident{model="m255:latest"}' in got
    assert 'model_resident{model="m256:latest"}' not in got


@pytest.mark.td("MN10")
def test_a_hung_capacity_probe_delays_no_write(
    fake_ollama: FakeOllama, sidecar: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stuck(settings: Any) -> Any:
        sampler = sampler_for(settings)

        async def never() -> dict[str, object]:
            await anyio.sleep_forever()
            raise AssertionError

        monkeypatch.setattr(sampler, "get", never)
        return sampler

    started(sidecar, fake_ollama, tmp_path, capacity=stuck)
    wait_for(lambda: file_rows(tmp_path).get("up") == "1")
    assert "capacity_measured_timestamp_seconds" not in file_rows(tmp_path)


@pytest.mark.td("MN10")
def test_a_hung_ps_delays_no_write_and_blocks_no_status(
    fake_ollama: FakeOllama, sidecar: Start, tmp_path: Path
) -> None:
    hold = Hold()
    fake_ollama.script("GET", "/api/version", VERSION)
    fake_ollama.script("GET", "/api/ps", hold)
    sc = started(sidecar, fake_ollama, tmp_path, health_probe_timeout_s=30)
    hold.wait_entered()
    wait_for(lambda: file_rows(tmp_path).get("up") == "1")
    assert "ollama_reachable" not in file_rows(tmp_path)
    # The metrics read holds its own connection, so status still reads Ollama.
    fake_ollama.script("GET", "/api/ps", ps())
    doc = httpx.get(f"{sc.url}/seriatim/status", timeout=20).json()
    assert doc["ollama"]["reachable"] is True
    assert doc["loaded_models"] == []
    hold.release_all()


@pytest.mark.td("MN10")
def test_no_directory_means_no_read(fake_ollama: FakeOllama, sidecar: Start) -> None:
    sc = sidecar(fake_ollama.url, gate=ready_gate()[0])
    time.sleep(0.2)
    assert sc.app.sources is None
    assert fake_ollama.requests == []


@pytest.mark.td("MN10")
def test_a_failing_read_is_logged_once_a_minute_and_the_loop_goes_on() -> None:
    events: list[str] = []
    slept: list[float] = []
    now = [1000.0]

    class Log:
        def event(self, name: str, **fields: object) -> None:
            events.append(str(fields["error"]))

    class Stop(BaseException):
        pass

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds
        if len(slept) == 6:
            raise Stop

    class Sampler:
        async def get(self) -> dict[str, object]:
            raise OSError("no probe")

    nothing: Any = None
    log: Any = Log()
    sampler: Any = Sampler()
    sources = metrics.Sources(
        nothing, nothing, nothing, sampler, nothing, 1.0, log,
        clock=lambda: now[0], sleep=sleep,
    )  # fmt: skip
    with pytest.raises(Stop):
        anyio.run(sources.run_capacity)
    assert slept == [metrics.INTERVAL_S] * 6
    assert events == ["OSError: no probe"] * 2
