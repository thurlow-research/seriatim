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
import urllib.error
import urllib.request
import uuid

import pytest

# Only against an Ollama named explicitly, as the `ppe` job does (#306 F17): these tests
# unload models and copy and delete a tag, so a plain run never reaches a local Ollama.
PPE_URL = os.environ.get("SERIATIM_PPE_URL", "")
pytestmark = pytest.mark.behaviour


@pytest.fixture(autouse=True)
def _ppe_only() -> None:
    """Skipped in a plain run; in CI a missing URL fails, so the `ppe` job losing it can't
    turn the capture into a silent skip (self-review R5). A fixture, not a module-level
    check, so the CI runs that deselect `behaviour` never meet it."""
    if PPE_URL:
        return
    if os.environ.get("CI"):
        pytest.fail("SERIATIM_PPE_URL is not set in CI: the unload capture would not run")
    pytest.skip("SERIATIM_PPE_URL is not set: the PPE capture only")


BASE_URL = PPE_URL.rstrip("/")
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


def request(method: str, path: str, body: dict) -> int:
    """The status of a request whose answer is not needed, an error status included."""
    req = urllib.request.Request(  # nosec B310 # PPE loopback URL from CI
        f"{BASE_URL}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:  # nosec B310 # PPE loopback URL from CI
            return r.status
    except urllib.error.HTTPError as e:
        with e:  # its socket is closed, not left to a ResourceWarning
            return e.code


def wait_gone(names: tuple[str, ...], within_s: float) -> float:
    """Seconds until none of `names` is listed; fails past `within_s`. One read per poll, and
    the time is checked before any answer is taken, an empty one included (#306 F16)."""
    started = time.monotonic()
    while True:
        listed = loaded()
        took = time.monotonic() - started
        assert took < within_s, f"{names}: /api/ps answered {listed} after {took:.1f} s"
        if not any(n in listed for n in names):
            return took
        time.sleep(POLL_S)


def test_a_model_deleted_while_loaded_answers_404_and_stays_until_its_keep_alive():
    """TD §2.3's deleted-model case (#306 F14): the delete leaves the runner loaded and the
    unload's manifest lookup fails, so the light can only turn red when the keep-alive ends
    (or Ollama restarts). A copy of the generation model shares its blobs, so deleting the
    copy leaves the model the P-tests use in place; the source is unloaded first, so the copy
    gets a runner of its own name. The copy's tag is new to this run (#306 F17), and only a
    copy this test made is deleted afterwards, so no tag that existed before is touched."""
    source, keep_s = "qwen2.5:0.5b", 10.0
    copy = f"seriatim-deleted-{uuid.uuid4().hex[:12]}:latest"
    request("POST", "/api/generate", {"model": source, "keep_alive": 0})
    wait_gone((source,), CONFIRM_S)
    copied = request("POST", "/api/copy", {"source": source, "destination": copy}) == 200
    assert copied
    try:
        body = {"model": copy, "prompt": "Hi", "stream": False, "keep_alive": f"{keep_s:g}s"}
        body["options"] = {"num_predict": 1}
        status, _ = post("/api/generate", body)
        assert status == 200
        assert copy in loaded()
        assert request("DELETE", "/api/delete", {"model": copy}) == 200
        unload = request("POST", "/api/generate", {"model": copy, "keep_alive": 0})
        still = copy in loaded()
        took = wait_gone((copy,), keep_s + 60)  # its keep-alive ends it
        print(
            f"unload capture: deleted {copy}: HTTP {unload}, listed after it: {still}, "
            f"gone after {took:.1f} s"
        )
        assert unload == 404
        assert still
    finally:
        request("DELETE", "/api/delete", {"model": copy})  # this run's own; 404 once deleted
        wait_gone((copy, source), keep_s + 60)  # the next tests need the memory
