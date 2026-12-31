"""MX1 and MN13 (TD-slice-4d §6): node-a's metrics file under a pinned `node_exporter` and
`promtool`, and the starter alert rules.

The two tools are the upstream release archives, checked against the SHA-256 below before
anything is read from them. Nothing watches these pins: a bump changes
the version and the digest together. Linux on x86-64 only, as the PPE is.
"""

import hashlib
import json
import math
import os
import platform
import re
import socket
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.behaviour

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "ppe" / "compose.yaml"
RULES = ROOT / "deploy" / "monitoring" / "seriatim-alerts.yml"
KEYS_FILE = Path(os.environ.get("SERIATIM_PPE_KEYS", str(ROOT / "ppe" / "data" / "keys.json")))
BASE_URL = os.environ.get("SERIATIM_BASE_URL")
MODEL = "qwen2.5:0.5b"
# The per-model series the generation below leaves in the file.
WANTED = [
    f'seriatim_node_request_duration_seconds_count{{kind="gated",model="{MODEL}"}}',
    f'seriatim_node_model_resident{{model="{MODEL}"}}',
]
# The host side of node-a's metrics bind mount (ppe/compose.yaml).
METRICS_DIR = ROOT / "ppe" / "data" / "metrics" / "textfile"
METRICS_FILE = METRICS_DIR / "seriatim_node.prom"
# The file is rewritten every 15 s, and /api/ps is read on the same beat (TD-slice-4d §2.3).
WAIT_S = 90.0
DOWNLOAD_S = 300.0  # for one archive

# name: (release URL, the archive's SHA-256, the one member taken from it)
TOOLS = {
    "promtool": (
        "https://github.com/prometheus/prometheus/releases/download/v3.17.0/"
        "prometheus-3.17.0.linux-amd64.tar.gz",
        "9a73a05033c76ccec9dba2285eabdd897d347186908fa79417356f915fdb9427",
        "prometheus-3.17.0.linux-amd64/promtool",
    ),
    "node_exporter": (
        "https://github.com/prometheus/node_exporter/releases/download/v1.13.1/"
        "node_exporter-1.13.1.linux-amd64.tar.gz",
        "5c00c5234f1ee45900b25539a5a0ab82146a098c15c16a4ec3bc855b597a6477",
        "node_exporter-1.13.1.linux-amd64/node_exporter",
    ),
}
SAMPLE = re.compile(r"^(?P<name>[a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(?P<labels>.*)\})? (?P<value>\S+)$")
LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def fetch(url: str, digest: str, archive: Path) -> None:
    """`url` at `archive`, its SHA-256 checked. A copy that already matches is kept, so the
    flake guard's repeated runs download it once; a failed download is tried three times."""
    for attempt in range(3):
        if archive.is_file():
            with archive.open("rb") as f:
                got = hashlib.file_digest(f, "sha256").hexdigest()
            if got == digest:
                return
            archive.unlink()
        deadline = time.monotonic() + DOWNLOAD_S
        try:
            with httpx.stream("GET", url, follow_redirects=True, timeout=60) as r:
                r.raise_for_status()
                with archive.open("wb") as out:
                    for chunk in r.iter_bytes():
                        assert time.monotonic() < deadline, f"{url}: over {DOWNLOAD_S} s"
                        out.write(chunk)
        except httpx.HTTPError:
            if attempt == 2:
                raise
            time.sleep(5)
    with archive.open("rb") as f:
        got = hashlib.file_digest(f, "sha256").hexdigest()
    assert got == digest, f"{url}: SHA-256 {got}, pinned {digest}"


@pytest.fixture(scope="module")
def tool(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str], Path]:
    """One pinned tool by name, fetched when a test first asks for it."""
    if sys.platform != "linux" or platform.machine() != "x86_64":
        pytest.skip("the pinned promtool and node_exporter are Linux x86-64 builds")
    out = tmp_path_factory.mktemp("tools")
    # On a CI runner the archives outlive the pytest process.
    cache = Path(os.environ.get("RUNNER_TEMP") or out)

    def get(name: str) -> Path:
        url, digest, member = TOOLS[name]
        path = out / name
        if not path.is_file():
            archive = cache / f"{name}-{digest}.tar.gz"
            fetch(url, digest, archive)
            with tarfile.open(archive) as tar:
                source = tar.extractfile(member)
                assert source is not None, f"{member} is not a file in {url}"
                path.write_bytes(source.read())
            path.chmod(0o755)
        return path

    return get


def run(*args: object, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        [str(a) for a in args], input=stdin, capture_output=True, timeout=120, check=False
    )
    output = (done.stdout + done.stderr).decode("utf-8", "replace")
    assert done.returncode == 0, output
    return output


def samples(text: str) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    """Each sample line of the text format, with `le` compared as a number."""
    out = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        m = SAMPLE.match(line)
        assert m, f"not a sample line: {line!r}"
        labels = dict(LABEL.findall(m["labels"] or ""))
        if "le" in labels:
            labels["le"] = str(float(labels["le"]))
        out[m["name"], frozenset(labels.items())] = float(m["value"])
    return out


def node_file() -> bytes:
    """node-a's metrics file as the host sees it, or nothing before the first write."""
    try:
        return METRICS_FILE.read_bytes()
    except FileNotFoundError:
        return b""


def file_after_a_request() -> bytes:
    """One good generation, then the first file that names its model, so the per-model
    families have series and `/api/ps` has listed it."""
    assert BASE_URL, "SERIATIM_BASE_URL is not set"
    key = json.loads(KEYS_FILE.read_text(encoding="utf-8"))["infer"]
    body = {"model": MODEL, "prompt": "Say hi.", "stream": False, "options": {"num_predict": 4}}
    started = time.time()  # an earlier run's file can still be in the directory
    deadline = time.monotonic() + WAIT_S
    while True:
        try:
            r = httpx.post(
                f"{BASE_URL.rstrip('/')}/api/generate",
                json=body,
                headers={"authorization": f"Bearer {key}"},
                timeout=120,
            )
        except httpx.TransportError as error:  # this file runs first: node-a may still be starting
            last = repr(error)
        else:
            # An earlier test's drain or quarantine refuses for a while.
            if r.status_code not in (429, 503):
                break
            last = r.text
        assert time.monotonic() < deadline, f"no answer from node-a: {last}"
        time.sleep(0.5)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + WAIT_S  # the generation may have taken most of the first
    while True:
        data = node_file()
        written_at = samples(data.decode("utf-8")).get(
            ("seriatim_node_metrics_timestamp_seconds", frozenset()), 0.0
        )
        if written_at >= started and all(w.encode() in data for w in WANTED):
            return data
        assert time.monotonic() < deadline, f"no file with {WANTED}:\n{data.decode()}"
        time.sleep(1)


def scrape(node_exporter: Path, directory: Path, log: Path) -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with log.open("wb") as out:
        proc = subprocess.Popen(
            [
                str(node_exporter),
                "--collector.disable-defaults",
                "--collector.textfile",
                f"--collector.textfile.directory={directory}",
                "--web.disable-exporter-metrics",
                f"--web.listen-address=127.0.0.1:{port}",
            ],
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                assert proc.poll() is None, log.read_text(errors="replace")
                try:
                    r = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=10, trust_env=False)
                    r.raise_for_status()
                    return r.text
                except httpx.TransportError:
                    assert time.monotonic() < deadline, log.read_text(errors="replace")
                    time.sleep(0.2)
        finally:
            proc.kill()
            proc.wait(timeout=10)


@pytest.mark.td("MX1")
def test_the_file_passes_promtool_and_node_exporter_serves_it(
    tool: Callable[[str], Path], tmp_path: Path
) -> None:
    if not BASE_URL:
        if os.environ.get("CI"):
            pytest.fail("SERIATIM_BASE_URL is not set in CI: MX1 would not run")
        pytest.skip("SERIATIM_BASE_URL is not set: the PPE only")
    # Both tools first: a download between the request and the scrape gives the model time to unload.
    run(tool("promtool"), "check", "rules", RULES)
    node_exporter = tool("node_exporter")
    file_after_a_request()

    # node_exporter reads the directory node-a writes. The file is replaced every 15 s, so a
    # scrape counts only when the file read before it is still there after it, with the
    # per-model series in it (#639).
    deadline = time.monotonic() + WAIT_S
    while True:
        data = node_file()
        text = scrape(node_exporter, METRICS_DIR, tmp_path / "node_exporter.log")
        if node_file() == data and all(w.encode() in data for w in WANTED):
            break
        assert time.monotonic() < deadline, (
            f"no scrape of an unchanged file with {WANTED}:\n{data.decode()}"
        )
    run(tool("promtool"), "check", "metrics", stdin=data)
    served = samples(text)
    assert served["node_textfile_scrape_error", frozenset()] == 0
    written = samples(data.decode("utf-8"))
    assert written
    missing = {
        series: value
        for series, value in written.items()
        if series not in served or not math.isclose(served[series], value)
    }
    assert not missing, f"not served as written: {missing}"


# --- MN13 -----------------------------------------------------------------------------------

MINUTES = 30


def series(name: str, instance: str, per_minute: float, **labels: str) -> dict[str, str]:
    """A counter of one node, rising `per_minute` each minute for MINUTES."""
    pairs = {"job": "nodes", "instance": instance, **labels}
    text = ",".join(f'{k}="{v}"' for k, v in pairs.items())
    return {"series": f"{name}{{{text}}}", "values": f"0+{per_minute}x{MINUTES}"}


def results(
    instance: str, failed: float = 0, ok: float = 0, unknown: float = 0
) -> list[dict[str, str]]:
    name = "seriatim_node_request_results_total"
    return [
        series(name, instance, n, kind="gated", result=result)
        for result, n in (("failed", failed), ("ok", ok), ("unknown", unknown))
    ]


def requests(instance: str, per_minute: float, status: str, kind: str = "gated") -> dict[str, str]:
    name = "seriatim_node_requests_total"
    return series(name, instance, per_minute, kind=kind, status=status)


def firing(name: str, *instances: str, **extra: str) -> dict[str, object]:
    return {
        "eval_time": f"{MINUTES - 1}m",
        "alertname": name,
        "exp_alerts": [
            {
                "exp_labels": {"job": "nodes", "instance": i, **extra},
                "exp_annotations": {"summary": SUMMARY[name].format(instance=i)},
            }
            for i in instances
        ],
    }


SUMMARY = {
    "SeriatimErrorRate": "{instance}: more than 10% of requests are failing",
    "SeriatimNodeMissing": "{instance}: the exporter target has no Seriatim metrics",
}


@pytest.mark.td("MN13")
def test_the_alert_rules_fire_on_the_right_node(
    tool: Callable[[str], Path], tmp_path: Path
) -> None:
    errors = "seriatim_node_errors_total"
    inputs = [
        # Fails every request it takes on (an Ollama 5xx counts as `failed` too).
        *results("all-fail", failed=6),
        requests("all-fail", 6, "5xx"),
        *results("healthy", ok=600),
        requests("healthy", 600, "2xx"),
        # The same, while most of its requests are refused: 429, or an offline 503.
        *results("busy-fail", failed=1),
        requests("busy-fail", 600, "4xx"),
        requests("busy-fail", 600, "5xx"),
        # The same, while most of its results can't be checked.
        *results("unknown-fail", failed=1, unknown=600),
        # Errors of management and unclassified requests are not results.
        *results("management", ok=6),
        requests("management", 600, "5xx", kind="seriatim"),
        requests("management", 600, "4xx", kind="unclassified"),
        series(errors, "management", 600, error_code="BAD_PATH"),
        # One target with no Seriatim sample, beside one with.
        {"series": 'up{job="nodes",instance="silent",seriatim="node"}', "values": "1x30"},
        {"series": 'up{job="nodes",instance="healthy",seriatim="node"}', "values": "1x30"},
        {
            "series": 'seriatim_node_metrics_timestamp_seconds{job="nodes",instance="healthy"}',
            "values": "0+60x30",
        },
    ]
    test = {
        "rule_files": [str(RULES)],
        "evaluation_interval": "1m",
        "tests": [
            {
                "interval": "1m",
                "input_series": inputs,
                "alert_rule_test": [
                    firing("SeriatimErrorRate", "all-fail", "busy-fail", "unknown-fail"),
                    firing("SeriatimNodeMissing", "silent", seriatim="node"),
                ],
            }
        ],
    }
    # JSON is YAML, so `promtool` reads it as it is.
    path = tmp_path / "alert_tests.json"
    path.write_text(json.dumps(test), encoding="utf-8")
    run(tool("promtool"), "test", "rules", path)
