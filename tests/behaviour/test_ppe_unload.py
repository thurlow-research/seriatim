"""The capture of the unload form on the PPE's pinned Ollama (TD-slice-4c §2.3; #306 F2).

Run only by the `ppe` job, straight against the PPE's Ollama (SERIATIM_PPE_URL), before the
sidecar's P-tests. For a generation model and an embedding model, each loaded first, it
sends the sidecar's own unload request, `POST /api/generate` with `{"model", "keep_alive": 0}`
and no prompt, and checks that the answer is a 2xx and that `/api/ps` stops listing the model
within the unloader's 15 s. The form whose evidence this is: an embedding model is unloaded
by it too, so the sidecar sends no `/api/embed` request (whose handler schedules a runner
before its empty-input return, so it can load a model that has gone). The rest of P13 runs
through the sidecar in S4c-4.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request

import pytest

pytestmark = pytest.mark.behaviour

BASE_URL = os.environ.get("SERIATIM_PPE_URL", "http://127.0.0.1:11434").rstrip("/")
CONFIRM_S = 15.0  # the unloader's UNLOAD_CONFIRM_S
POLL_S = 0.5


def post(path: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(  # nosec B310 # PPE loopback URL from CI
        f"{BASE_URL}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:  # nosec B310 # PPE loopback URL from CI
        return r.status, json.load(r)


def loaded() -> list[str]:
    with urllib.request.urlopen(f"{BASE_URL}/api/ps", timeout=30) as r:  # nosec B310 # PPE loopback URL from CI
        assert r.status == 200
        return [m["name"] for m in json.load(r)["models"]]


def load(model: str, kind: str) -> None:
    if kind == "embedding":
        status, _ = post("/api/embed", {"model": model, "input": ["x"], "keep_alive": "5m"})
    else:
        body = {"model": model, "prompt": "Hi", "stream": False, "keep_alive": "5m"}
        body["options"] = {"num_predict": 1}
        status, _ = post("/api/generate", body)
    assert status == 200
    assert model in loaded(), f"{model} not listed after loading it"


@pytest.mark.parametrize(
    ("model", "kind"), [("qwen2.5:0.5b", "generation"), ("all-minilm:22m", "embedding")]
)
def test_the_unload_form_unloads_each_model_type(model: str, kind: str):
    load(model, kind)
    status, answer = post("/api/generate", {"model": model, "keep_alive": 0})
    started = time.monotonic()
    while True:
        listed = loaded()
        took = time.monotonic() - started
        # Every read, the empty one included, must answer inside the window (#306 F9).
        assert took < CONFIRM_S, f"{model}: /api/ps answered {listed} after {took:.1f} s"
        if model not in listed:
            break
        time.sleep(POLL_S)
    print(
        f"unload capture: {kind} {model}: HTTP {status}, done_reason="
        f"{answer.get('done_reason')!r}, gone after {took:.1f} s"
    )
    assert 200 <= status < 300
