"""`capacity.py` (TD-slice-4b §2.1): the sampler (M14), and, unmarked, the report's shape,
recording and replay, and the selection's skeleton.

The sampler's measurements are fakes: synchronous functions that may block on an event the
test releases. The cache's age runs on an injected clock; the give-up instant needs real
time, so those tests shrink `GRACE_S` (whose value M14 checks on its own) and the timeout.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

import anyio
import jsonschema
import pytest
import yaml
from harness import CONTRACT_PATH, TIMING_BOUND_S, WAIT_S

from seriatim_node import capacity
from seriatim_node.capacity import (
    GRACE_S,
    KILL_WAIT_S,
    MIB,
    TIMED_OUT,
    Attempt,
    CapacitySampler,
    Context,
    Device,
    Found,
    Measured,
    Metal,
    Ran,
    Recording,
    RecordingHost,
    ReplayError,
    ReplayHost,
    SysctlFailed,
    SysctlMissing,
    Tree,
    load_recording,
    parse_recording,
    recording_json,
    report,
    select,
    unavailable,
)
from seriatim_node.probe_raw import APPS, INVENTORY

WALL = 1_796_637_600.123  # 2026-12-07T10:00:00.123Z


class Log:
    """`RequestLog.event`'s signature, keeping the lines."""

    def __init__(self) -> None:
        self.lines: list[dict[str, object]] = []

    def event(self, name: str, *, level: str, **fields: object) -> None:
        self.lines.append({"event": name, "level": level, **fields})


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Counting:
    """A measurement that counts its calls and, if `gate` is given, waits for it."""

    def __init__(self, result: Measured | None = None, gate: threading.Event | None = None):
        self.result = result or Measured("none")
        self.gate = gate
        self.calls = 0
        self.deadlines: list[float] = []
        self.threads: list[threading.Thread] = []

    def __call__(self, deadline: float) -> Measured:
        self.calls += 1
        self.deadlines.append(deadline)
        self.threads.append(threading.current_thread())
        if self.gate is not None:
            assert self.gate.wait(WAIT_S + 10)
        return self.result


def sampler(
    measure: Callable[[float], Measured],
    *,
    clock: Callable[[], float] | None = None,
    wall: Callable[[], float] = lambda: WALL,
    timeout_s: float = 10.0,
    max_age_s: float = 5.0,
    context: Context | None = None,
    log: Log | None = None,
) -> CapacitySampler:
    return CapacitySampler(
        measure,
        context or Context(),
        log or Log(),  # type: ignore[arg-type]
        timeout_s=timeout_s,
        max_age_s=max_age_s,
        clock=clock or Clock(),
        wall=wall,
    )


def get(s: CapacitySampler) -> dict[str, object]:
    return anyio.run(s.get)


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> float:
    """A give-up instant 0.3 s after a measurement starts: timeout 0.1 s, grace 0.2 s. Only
    for tests that wait for the instant, never for those that measure it (below)."""
    monkeypatch.setattr(capacity, "GRACE_S", 0.2)
    return 0.1


# The tests that measure the give-up instant use the real GRACE_S and a give-up instant of
# 2 s, well past TIMING_BOUND_S (0.5 s on CI), so an answer at once, or a whole bound waited
# from a late join, falls outside the tolerance.
LONG_S = 0.5
GIVE_UP_S = LONG_S + GRACE_S


# --- M14: the cache -------------------------------------------------------------------------------


@pytest.mark.td("M14")
def test_the_cache_holds_for_five_seconds_on_the_monotonic_clock():
    clock, wall, measure = Clock(), Clock(WALL), Counting()
    s = sampler(measure, clock=clock, wall=wall)
    first = get(s)
    assert first["measured_at"] == "2026-12-07T10:00:00.123Z"
    clock.t += 5.0  # exactly 5 s: still cached
    wall.t += 3600  # the wall clock steps forward an hour: still cached
    assert get(s) is first
    assert measure.calls == 1
    clock.t += 0.001  # past 5 s
    wall.t = WALL - 3600  # the wall clock steps back an hour: measured all the same
    second = get(s)
    assert measure.calls == 2
    assert second["measured_at"] == "2026-12-07T09:00:00.123Z"


@pytest.mark.td("M14")
def test_the_age_counts_from_the_result_not_the_start():
    clock = Clock()

    def slow(deadline: float) -> Measured:
        clock.t += 4.0  # the measurement takes 4 s on the clock
        return Measured("none")

    s = sampler(slow, clock=clock)
    get(s)
    clock.t += 5.0
    s._measure = Counting()  # type: ignore[assignment]
    get(s)
    assert s._measure.calls == 0  # type: ignore[attr-defined]


@pytest.mark.td("M14")
def test_an_unavailable_report_is_cached_too():
    measure = Counting(unavailable("nvidia-smi timed out"))
    s = sampler(measure)
    assert get(s)["error"] == "nvidia-smi timed out"
    assert get(s)["error"] == "nvidia-smi timed out"
    assert measure.calls == 1


@pytest.mark.td("M14")
def test_the_deadline_is_the_start_plus_the_timeout():
    measure = Counting()
    get(sampler(measure, clock=Clock(50.0), timeout_s=7.0))
    assert measure.deadlines == [57.0]


# --- M14: one at a time ---------------------------------------------------------------------------


@pytest.mark.td("M14")
def test_ten_concurrent_gets_start_one_measurement():
    gate = threading.Event()
    measure = Counting(gate=gate)
    s = sampler(measure)
    results: list[dict[str, object]] = []

    async def main() -> None:
        async def one() -> None:
            results.append(await s.get())

        async with anyio.create_task_group() as tg:
            for _ in range(10):
                tg.start_soon(one)
            await anyio.sleep(0.05)
            gate.set()

    anyio.run(main)
    assert measure.calls == 1
    assert len(results) == 10
    assert all(r is results[0] for r in results)


@pytest.mark.td("M14")
def test_a_cancelled_waiter_does_not_stop_the_measurement():
    gate = threading.Event()
    measure = Counting(Measured("none", warnings=("w",)), gate=gate)
    s = sampler(measure)

    async def main() -> dict[str, object]:
        async with anyio.create_task_group() as tg:
            tg.start_soon(s.get)
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
        gate.set()
        with anyio.fail_after(WAIT_S):
            while s.last() is None:
                await anyio.sleep(0.01)
        return await s.get()

    doc = anyio.run(main)
    assert doc["warnings"] == ["w"]
    assert measure.calls == 1


@pytest.mark.td("M14")
def test_the_measurement_runs_in_a_daemon_thread_of_its_own():
    measure = Counting()
    get(sampler(measure))
    (thread,) = measure.threads
    assert thread is not threading.main_thread()
    assert thread.daemon
    assert thread.name == "seriatim-capacity"


# --- M14: the bound -------------------------------------------------------------------------------


@pytest.mark.td("M14")
def test_grace_is_the_kill_wait_and_half_a_second():
    assert KILL_WAIT_S == 1.0
    assert GRACE_S == KILL_WAIT_S + 0.5


@pytest.mark.td("M14")
def test_a_measurement_held_past_the_bound_times_out_and_starts_no_other():
    gate = threading.Event()
    measure = Counting(gate=gate)
    log = Log()
    s = sampler(measure, clock=time.perf_counter, timeout_s=LONG_S, max_age_s=0.0, log=log)
    try:
        t0 = time.perf_counter()
        doc = get(s)
        elapsed = time.perf_counter() - t0
        assert doc["source"] == "unavailable" and doc["error"] == TIMED_OUT
        assert GIVE_UP_S - TIMING_BOUND_S < elapsed < GIVE_UP_S + TIMING_BOUND_S
        assert s.last() is doc
        assert log.lines[-1]["level"] == "WARNING"
        # Past the cache, the held thread answers at once, and no second thread starts.
        t0 = time.perf_counter()
        again = get(s)
        assert time.perf_counter() - t0 < TIMING_BOUND_S
        assert again["error"] == TIMED_OUT
        assert measure.calls == 1
    finally:
        gate.set()


@pytest.mark.td("M14")
def test_a_late_waiter_waits_only_until_the_give_up_instant():
    gate = threading.Event()
    s = sampler(Counting(gate=gate), clock=time.perf_counter, timeout_s=LONG_S)
    first_ends: list[float] = []
    late_ends: list[float] = []
    joined = GIVE_UP_S - 0.5  # 1.5 s: the late waiter has 0.5 s left

    async def main() -> None:
        async def first() -> None:
            await s.get()
            first_ends.append(time.perf_counter())

        async def second() -> None:
            await anyio.sleep(joined)
            await s.get()
            late_ends.append(time.perf_counter())

        async with anyio.create_task_group() as tg:
            tg.start_soon(first)
            tg.start_soon(second)

    t0 = time.perf_counter()
    try:
        anyio.run(main)
    finally:
        gate.set()
    # The late waiter ends with the first, at the give-up instant: had it waited a whole
    # bound from when it joined, it would end 1.5 s after the first.
    assert abs(late_ends[0] - first_ends[0]) < TIMING_BOUND_S
    assert GIVE_UP_S - TIMING_BOUND_S < late_ends[0] - t0 < GIVE_UP_S + TIMING_BOUND_S


@pytest.mark.td("M14")
def test_with_its_only_waiter_gone_the_first_get_after_the_bound_times_out_at_once(quick):
    gate = threading.Event()
    measure = Counting(gate=gate)
    s = sampler(measure, clock=time.perf_counter, timeout_s=quick)

    async def main() -> dict[str, object]:
        async with anyio.create_task_group() as tg:
            tg.start_soon(s.get)
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
        await anyio.sleep(0.35)  # past the give-up instant, the thread still held
        t0 = time.perf_counter()
        doc = await s.get()
        assert time.perf_counter() - t0 < TIMING_BOUND_S
        return doc

    try:
        doc = anyio.run(main)
    finally:
        gate.set()
    assert doc["error"] == TIMED_OUT
    assert measure.calls == 1


@pytest.mark.td("M14")
def test_a_late_result_is_dropped_and_the_next_get_measures_afresh(quick):
    gate = threading.Event()
    measure = Counting(Measured("none", warnings=("late",)), gate=gate)

    async def main() -> None:
        s = CapacitySampler(
            measure, Context(), Log(), timeout_s=quick, clock=time.perf_counter, wall=lambda: WALL
        )  # type: ignore[arg-type]
        timed_out = await s.get()
        assert timed_out["error"] == TIMED_OUT
        gate.set()  # the held thread returns now
        with anyio.fail_after(WAIT_S):
            while s._held is not None:
                await anyio.sleep(0.01)
        assert await s.get() is timed_out  # dropped: the timeout stays cached
        s._cached_at -= 10  # the cache ages out
        fresh = await s.get()
        assert fresh["warnings"] == ["late"]
        assert measure.calls == 2

    anyio.run(main)


@pytest.mark.td("M14")
def test_a_result_handed_back_after_the_loop_closed_is_dropped_without_blocking(quick):
    gate = threading.Event()
    measure = Counting(gate=gate)
    s = sampler(measure, clock=time.perf_counter, timeout_s=quick)
    assert get(s)["error"] == TIMED_OUT  # the loop closes when anyio.run returns
    gate.set()
    (thread,) = measure.threads
    thread.join(WAIT_S)
    assert not thread.is_alive()


@pytest.mark.td("M14")
def test_a_result_after_the_give_up_instant_is_dropped_though_no_get_came_since():
    gate = threading.Event()
    clock, log = Clock(), Log()
    measure = Counting(Measured("none", warnings=("late",)), gate=gate)
    s = sampler(measure, clock=clock, log=log)

    async def main() -> None:
        async with anyio.create_task_group() as tg:  # the only waiter, cancelled
            tg.start_soon(s.get)
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
        clock.t += 10.0 + GRACE_S  # the give-up instant, with no get since
        gate.set()
        with anyio.fail_after(WAIT_S):
            while s.last() is None:
                await anyio.sleep(0.01)

    anyio.run(main)
    doc = s.last()
    assert doc is not None and doc["error"] == TIMED_OUT  # not the late result
    assert log.lines[-1]["error"] == TIMED_OUT and log.lines[-1]["level"] == "WARNING"
    assert s._running is None and s._held is None  # its thread has ended
    clock.t += 5.001
    assert get(s)["warnings"] == ["late"]  # the cache aged out: measured afresh
    assert measure.calls == 2


@pytest.mark.td("M14")
def test_a_thread_that_ends_after_its_loop_closed_is_held_no_longer(quick):
    gate = threading.Event()
    measure = Counting(gate=gate)
    s = sampler(measure, clock=time.perf_counter, timeout_s=quick, max_age_s=0.0)
    assert get(s)["error"] == TIMED_OUT  # one loop, closed when anyio.run returns
    gate.set()
    (thread,) = measure.threads
    thread.join(WAIT_S)
    assert get(s)["source"] == "none"  # another loop: the held mark has cleared
    assert measure.calls == 2


@pytest.mark.td("M14")
def test_a_probe_raising_a_base_exception_still_finishes_its_run():
    class Stop(BaseException):
        pass

    def stopped(deadline: float) -> Measured:
        raise Stop

    s = sampler(stopped, timeout_s=WAIT_S)
    t0 = time.perf_counter()
    doc = get(s)
    assert time.perf_counter() - t0 < TIMING_BOUND_S  # not held to the give-up instant
    assert doc["error"] == "capacity probe failed: Stop"
    assert s._running is None and s._held is None


@pytest.mark.td("M14")
def test_a_thread_that_cannot_start_is_a_failed_probe_and_cached(monkeypatch):
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    log, measure = Log(), Counting()
    s = sampler(measure, log=log)
    doc = get(s)
    assert doc["error"] == "capacity probe failed: RuntimeError"
    assert log.lines[-1]["exception"] == "RuntimeError"
    assert get(s) is doc  # cached like any other
    assert s._running is None and measure.calls == 0


@pytest.mark.td("M14")
def test_the_waiters_are_released_even_if_storing_the_result_raises():
    class Failing(Log):
        def event(self, name: str, *, level: str, **fields: object) -> None:
            raise OSError("the log is gone")

    s = sampler(Counting(), log=Failing(), timeout_s=WAIT_S)

    async def main() -> dict[str, object]:
        with anyio.fail_after(WAIT_S):  # well before the give-up instant, WAIT_S + GRACE_S
            return await s.get()

    assert anyio.run(main)["source"] == "none"


@pytest.mark.td("M14")
def test_a_probe_that_raises_is_unavailable_with_its_type_only():
    log = Log()

    def broken(deadline: float) -> Measured:
        raise ReplayError("/a/path GPU-0a1b2c3d")

    clock = Clock()
    s = sampler(broken, clock=clock, log=log)
    doc = get(s)
    assert doc["source"] == "unavailable"
    assert doc["error"] == "capacity probe failed: ReplayError"
    (line,) = log.lines
    assert line["level"] == "ERROR"
    assert line["exception"] == "ReplayError"
    assert "/a/path" not in json.dumps(line)
    clock.t += 5.0
    assert get(s) is doc  # cached: no measurement, no line
    assert len(log.lines) == 1
    clock.t += 0.001
    get(s)  # the same report again, and the line again: each raise is a fault (§2.8)
    assert [(x["level"], x["exception"]) for x in log.lines] == [("ERROR", "ReplayError")] * 2


# --- M14: last(), the context, measured_at --------------------------------------------------------


@pytest.mark.td("M14")
def test_last_is_none_first_and_then_the_last_report_whatever_its_age():
    clock, measure = Clock(), Counting()
    s = sampler(measure, clock=clock)
    assert s.last() is None
    assert measure.calls == 0
    doc = get(s)
    clock.t += 60
    assert s.last() is doc
    assert measure.calls == 1


@pytest.mark.td("M14")
def test_the_context_settings_are_in_every_report():
    for m in (Measured("none"), unavailable("x"), Measured("apple-metal", 1, "wired_limit")):
        doc = get(sampler(Counting(m)))
        assert (doc["default_num_ctx"], doc["kv_cache_type"], doc["flash_attention"]) == (
            None,
            None,
            None,
        )
        ctx = Context(default_num_ctx=8192, kv_cache_type="q8_0", flash_attention=False)
        doc = get(sampler(Counting(m), context=ctx))
        assert (doc["default_num_ctx"], doc["kv_cache_type"], doc["flash_attention"]) == (
            8192,
            "q8_0",
            False,
        )


@pytest.mark.td("M14")
def test_measured_at_is_the_probes_at_when_set_else_the_end():
    ends = iter([WALL + 9.0])
    doc = get(sampler(Counting(Measured("none", at=WALL)), wall=lambda: next(ends)))
    assert doc["measured_at"] == "2026-12-07T10:00:00.123Z"
    doc = get(sampler(Counting(Measured("none")), wall=lambda: WALL + 9.0))
    assert doc["measured_at"] == "2026-12-07T10:00:09.123Z"


# --- M14: the logs --------------------------------------------------------------------------------


@pytest.mark.td("M14")
def test_the_capacity_line_is_written_on_a_change_only():
    clock, log = Clock(), Log()
    results = iter(
        [
            Measured("none"),
            Measured("none"),  # unchanged: no line
            Measured("none", warnings=("CUDA_VISIBLE_DEVICES hides every GPU",)),
            Measured("none", warnings=("CUDA_VISIBLE_DEVICES hides every GPU",)),
            unavailable("nvidia-smi timed out"),
            unavailable("inventory changed"),  # the error changed
            Measured("nvidia-smi", 5 * MIB, "free_only", transition=True),
            Measured("nvidia-smi", 6 * MIB, "free_only"),  # transition changed
            Measured("nvidia-smi", 7 * MIB, "free_only"),  # a figure alone: no line
            Measured("nvidia-smi", 7 * MIB, "free_plus_ps"),  # basis changed
        ]
    )
    s = sampler(lambda d: next(results), clock=clock, log=log)
    for _ in range(10):
        get(s)
        clock.t += 6
    assert [(line["level"], line["source"], line["error"]) for line in log.lines] == [
        ("INFO", "none", None),
        ("INFO", "none", None),
        ("WARNING", "unavailable", "nvidia-smi timed out"),
        ("WARNING", "unavailable", "inventory changed"),
        ("WARNING", "nvidia-smi", None),
        ("INFO", "nvidia-smi", None),
        ("INFO", "nvidia-smi", None),
    ]
    assert log.lines[1]["warnings"] == ["CUDA_VISIBLE_DEVICES hides every GPU"]
    assert log.lines[4]["usable_bytes"] == 5 * MIB
    assert log.lines[6]["basis"] == "free_plus_ps"
    assert set(log.lines[0]) == {
        "event",
        "level",
        "source",
        "basis",
        "error",
        "warnings",
        "usable_bytes",
    }
    assert {line["event"] for line in log.lines} == {"capacity"}


@pytest.mark.td("M14")
def test_an_unexpected_name_is_logged_once_per_pid_with_the_basename_only():
    clock, log = Clock(), Log()
    names = ((4242, "game.exe"), (4243, "render"))
    s = sampler(Counting(Measured("none", unexpected_names=names)), clock=clock, log=log)
    get(s)
    clock.t += 6
    get(s)
    s._measure = Counting(Measured("none", unexpected_names=((4242, "game.exe"), (7, "x"))))  # type: ignore[assignment]
    clock.t += 6
    get(s)
    named = [line for line in log.lines if line["event"] == "capacity_tree_name"]
    assert named == [
        {"event": "capacity_tree_name", "level": "INFO", "basename": "game.exe"},
        {"event": "capacity_tree_name", "level": "INFO", "basename": "render"},
        {"event": "capacity_tree_name", "level": "INFO", "basename": "x"},
    ]


@pytest.mark.td("M14")
def test_no_pid_path_name_or_uuid_reaches_a_line():
    """Every field a `Measured` can carry them in. A command's `stderr` and the `/api/ps` body
    have no field here (`Ran` keeps no `stderr`, the probe keeps only `Σ size_vram`): M14's
    row sends those clauses to CP4 and CP8."""
    secrets = ["4242", "4243", "/home/someone/bin", "someone", "Secret GPU", "GPU-0a1b2c3d"]
    device = Device(0, "GPU-0a1b2c3d-x", "Secret GPU", 10, 5, 5, 0, 5, "free_plus_ollama")
    m = Measured(
        "nvidia-smi",
        5,
        "free_plus_ollama",
        devices=(device,),
        unexpected_names=((4242, "/home/someone/bin/render"), (4243, "C:\\Users\\someone\\g.exe")),
    )
    log = Log()
    get(sampler(Counting(m), log=log))
    text = json.dumps(log.lines)
    for secret in secrets:
        assert secret not in text
    named = [line["basename"] for line in log.lines if line["event"] == "capacity_tree_name"]
    assert named == ["render", "g.exe"]  # the sampler takes the basename itself


# --- The report (unmarked: K-CAP1 checks every M report from S4b-3) -------------------------------


@pytest.fixture(scope="module")
def capacity_schema() -> jsonschema.Draft202012Validator:
    contract = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    components = contract["components"]
    return jsonschema.Draft202012Validator(
        {**components["schemas"]["Capacity"], "components": components},
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )


AT = "2026-12-07T10:00:00.123Z"
DEVICE = Device(
    0, "GPU-x", "gpu-0", 24 * 1024 * MIB, 9 * MIB, 15 * MIB, 8 * MIB, 23 * MIB, "free_plus_ollama"
)


def test_an_unavailable_report_is_one_shape(capacity_schema):
    doc = report(unavailable("inventory changed"), Context(), AT)
    assert doc == {
        "source": "unavailable",
        "usable_bytes": None,
        "basis": None,
        "devices": [],
        "default_num_ctx": None,
        "kv_cache_type": None,
        "flash_attention": None,
        "measured_at": AT,
        "error": "inventory changed",
    }
    capacity_schema.validate(doc)


def test_a_none_report(capacity_schema):
    doc = report(Measured("none", warnings=("w",)), Context(2048), AT)
    assert list(doc) == [
        "source",
        "usable_bytes",
        "basis",
        "devices",
        "default_num_ctx",
        "kv_cache_type",
        "flash_attention",
        "measured_at",
        "warnings",
    ]
    assert doc["warnings"] == ["w"] and doc["default_num_ctx"] == 2048
    capacity_schema.validate(doc)


def test_an_nvidia_report_lists_its_devices(capacity_schema):
    m = Measured(
        "nvidia-smi", DEVICE.usable_bytes, "free_plus_ollama", devices=(DEVICE,), transition=True
    )
    doc = report(m, Context(), AT)
    assert doc["transition"] is True
    assert doc["devices"] == [
        {
            "index": 0,
            "uuid": "GPU-x",
            "name": "gpu-0",
            "total_bytes": 24 * 1024 * MIB,
            "used_bytes": 9 * MIB,
            "free_bytes": 15 * MIB,
            "ollama_used_bytes": 8 * MIB,
            "usable_bytes": 23 * MIB,
            "basis": "free_plus_ollama",
        }
    ]
    assert "total_bytes" not in doc and "error" not in doc and "warnings" not in doc
    capacity_schema.validate(doc)
    assert "transition" not in report(
        Measured("nvidia-smi", 1, "free_only", devices=(DEVICE,)), Context(), AT
    )


def test_an_apple_report_has_the_apple_fields(capacity_schema):
    m = Measured(
        "apple-metal",
        96 * 1024 * MIB,
        "wired_limit",
        total_bytes=128 * 1024 * MIB,
        wired_limit_mb=98304,
        memory_pressure="normal",
    )
    doc = report(m, Context(), AT)
    assert (doc["total_bytes"], doc["wired_limit_mb"], doc["memory_pressure"]) == (
        128 * 1024 * MIB,
        98304,
        "normal",
    )
    assert "pressure_error" not in doc
    capacity_schema.validate(doc)
    m = Measured(
        "apple-metal",
        1,
        "wired_limit",
        total_bytes=1,
        wired_limit_mb=0,
        pressure_error="pressure level unreadable",
    )
    doc = report(m, Context(), AT)
    assert doc["memory_pressure"] is None and doc["pressure_error"] == "pressure level unreadable"
    capacity_schema.validate(doc)


def test_rfc3339_rounds_to_the_millisecond():
    assert capacity.rfc3339(WALL) == AT
    assert capacity.rfc3339(WALL + 0.0004) == AT
    assert capacity.rfc3339(WALL + 0.0006) == "2026-12-07T10:00:00.124Z"


def test_probe_failed_names_the_type_only():
    assert capacity.probe_failed(ValueError("secret")) == "capacity probe failed: ValueError"


# --- Recording and replay (unmarked: M15 replays the fixtures from S4b-3) -------------------------

INV = Ran(0, "0, GPU-x, gpu-0, 100, 10, 90, b\n")
APP = Ran(0, "")
TREE = Tree(frozenset({101, 102}), None, ("cgroup v1: re-parented runners are not found",))
PS: capacity.PsRead = ([{"name": "model-0", "size": 1, "size_vram": 1}], None)
ATTEMPT = Attempt(INV, APP, TREE, PS, Ran(None, ""))


class Answers:
    """A host answering from fixed values, counting what it is asked."""

    platform = "linux"

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.runs = iter([INV, APP, Ran(None, ""), INV, APP, Ran(None, "")])

    def which(self, name: str) -> str | None:
        self.asked.append("which")
        return "/placeholder/nvidia-smi" if name == "nvidia-smi" else None

    def run(self, argv, timeout_s: float) -> Ran:
        self.asked.append(f"{argv[1]} {timeout_s}")
        return next(self.runs)

    def api_ps(self, timeout_s: float) -> capacity.PsRead:
        self.asked.append(f"api_ps {timeout_s}")
        return PS

    def service_tree(self, service: str, timeout_s: float) -> Tree:
        self.asked.append(f"service_tree {service} {timeout_s}")
        return TREE

    def find_ollama_service(self, default: str) -> Found:
        return Found(default, "default")

    def sysctl(self, name: str) -> capacity.Sysctl:
        return {"a": 1, "b": SysctlMissing()}.get(name, SysctlFailed())

    def metal(self) -> Metal | None:
        return Metal(True, 5)


def attempt(host: capacity.Host) -> None:
    host.run(INVENTORY, 2)
    host.run(APPS, 2)
    host.service_tree("s", 2)
    host.api_ps(2)
    host.run(INVENTORY, 2)


def test_a_recording_host_passes_through_and_records_each_kind():
    inner = Answers()
    rec = RecordingHost(inner)
    assert rec.platform == "linux"
    assert rec.which("nvidia-smi") == "/placeholder/nvidia-smi"
    assert rec.which("other") is None
    assert (
        rec.sysctl("a") == 1
        and rec.sysctl("b") == SysctlMissing()
        and rec.sysctl("c") == SysctlFailed()
    )
    assert rec.metal() == Metal(True, 5)
    assert rec.find_ollama_service("d") == Found("d", "default")
    attempt(rec)
    attempt(rec)
    r = rec.recording("0", "PCI_BUS_ID", "svc")
    assert r == Recording(
        platform="linux",
        cuda_visible_devices="0",
        cuda_device_order="PCI_BUS_ID",
        ollama_service="svc",
        which={"nvidia-smi": "/placeholder/nvidia-smi", "other": None},
        sysctl={"a": 1, "b": SysctlMissing(), "c": SysctlFailed()},
        metal_recorded=True,
        metal=Metal(True, 5),
        found=Found("d", "default"),
        attempts=(ATTEMPT, ATTEMPT),
    )
    one = [f"{INVENTORY[1]} 2", f"{APPS[1]} 2", "service_tree s 2", "api_ps 2"]
    assert [a for a in inner.asked if a != "which"] == [*one, f"{INVENTORY[1]} 2"] * 2


def test_a_recording_host_with_no_once_calls_records_none():
    r = RecordingHost(Answers()).recording("GPU-x", None, "s")
    assert r == Recording("linux", "GPU-x", None, "s")
    assert (r.metal_recorded, r.metal, r.found) == (False, None, None)
    assert parse_recording(recording_json(r)) == r  # the settings survive the JSON


def test_a_recording_host_refuses_calls_out_of_order_and_an_incomplete_attempt():
    inner = Answers()
    rec = RecordingHost(inner)
    with pytest.raises(ReplayError):
        rec.run(APPS, 2)  # apps before inventory_a
    with pytest.raises(ReplayError):
        rec.run(("nvidia-smi", "--other"), 2)
    rec.run(INVENTORY, 2)
    with pytest.raises(ReplayError, match="incomplete"):
        rec.recording(None, None, "s")


def test_a_recording_host_checks_the_order_before_the_real_call():
    inner = Answers()
    rec = RecordingHost(inner)
    for call in (
        lambda: rec.run(APPS, 2),
        lambda: rec.service_tree("s", 2),
        lambda: rec.api_ps(2),
    ):
        with pytest.raises(ReplayError, match="where inventory_a was due"):
            call()
    assert inner.asked == []  # nothing was run or read
    rec.run(INVENTORY, 2)  # and nothing moved: inventory_a is still the call due
    with pytest.raises(ReplayError, match="api_ps called where apps was due"):
        rec.api_ps(2)
    assert inner.asked == [f"{INVENTORY[1]} 2"]


def test_a_recording_survives_its_json_and_a_file(tmp_path: Path):
    rec = RecordingHost(Answers())
    rec.which("nvidia-smi")
    rec.sysctl("a")
    rec.sysctl("b")
    rec.sysctl("c")
    rec.metal()
    rec.find_ollama_service("d")
    attempt(rec)
    r = rec.recording(None, None, "s")
    doc = recording_json(r)
    assert doc["once"] == {
        "which": {"nvidia-smi": "/placeholder/nvidia-smi"},
        "sysctl": {"a": 1, "b": {"missing": True}, "c": {"failed": True}},
        "metal": {"has_unified_memory": True, "recommended_max_working_set": 5},
        "find_ollama_service": {"service": "d", "reason": "default"},
    }
    assert doc["attempts"][0]["service_tree"] == {
        "pids": [101, 102],
        "error": None,
        "warnings": ["cgroup v1: re-parented runners are not found"],
    }
    assert parse_recording(json.loads(json.dumps(doc))) == r
    path = tmp_path / "r.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert load_recording(path) == r


def test_an_empty_once_and_a_null_metal_round_trip():
    r = Recording("darwin", None, None, "s", metal_recorded=True, metal=None)
    doc = recording_json(r)
    assert doc["once"] == {"metal": None}
    assert parse_recording(doc) == r
    bare = Recording("linux", None, None, "s")
    assert recording_json(bare)["once"] == {}
    assert parse_recording(recording_json(bare)) == bare


def good_doc() -> dict:
    rec = RecordingHost(Answers())
    rec.which("nvidia-smi")
    rec.metal()
    rec.find_ollama_service("d")
    attempt(rec)
    return recording_json(rec.recording(None, None, "s"))


def broken(edit: Callable[[dict], object]) -> dict:
    doc = good_doc()
    edit(doc)
    return doc


@pytest.mark.parametrize(
    "doc",
    [
        [],
        broken(lambda d: d.pop("once")),
        broken(lambda d: d.update(extra=1)),
        broken(lambda d: d.update(platform=1)),
        broken(lambda d: d["settings"].update(ollama_service=None)),
        broken(lambda d: d["settings"].update(cuda_device_order=1)),
        broken(lambda d: d["settings"].pop("cuda_visible_devices")),
        broken(lambda d: d.update(attempts={})),
        broken(lambda d: d["attempts"][0].pop("apps")),
        broken(lambda d: d["attempts"][0]["apps"].update(exit_code="0")),
        broken(lambda d: d["attempts"][0]["apps"].update(exit_code=True)),
        broken(lambda d: d["attempts"][0]["apps"].update(stdout=None)),
        broken(lambda d: d["attempts"][0]["apps"].update(overflow=0)),
        broken(lambda d: d["attempts"][0]["apps"].update(refused=None)),
        broken(lambda d: d["attempts"][0]["apps"].update(more=1)),
        broken(lambda d: d["attempts"][0]["service_tree"].update(pids={})),
        broken(lambda d: d["attempts"][0]["service_tree"].update(pids=["1"])),
        broken(lambda d: d["attempts"][0]["service_tree"].update(warnings=[1])),
        broken(lambda d: d["attempts"][0]["service_tree"].update(warnings=None)),
        broken(lambda d: d["attempts"][0]["service_tree"].update(error=1)),
        broken(lambda d: d["attempts"][0]["api_ps"].update(models={})),
        broken(lambda d: d["attempts"][0]["api_ps"].update(models=[1])),
        broken(lambda d: d["attempts"][0]["api_ps"].update(error=1)),
        broken(lambda d: d.update(once=[])),
        broken(lambda d: d["once"].update(other=1)),
        broken(lambda d: d["once"].update(which=[])),
        broken(lambda d: d["once"].update(which={"nvidia-smi": 1})),
        broken(lambda d: d["once"].update(sysctl=[])),
        broken(lambda d: d["once"].update(sysctl={"a": "1"})),
        broken(lambda d: d["once"].update(sysctl={"a": {"missing": False}})),
        broken(lambda d: d["once"].update(sysctl={"a": {"missing": 1}})),  # == True, not True
        broken(lambda d: d["once"].update(sysctl={"a": {"failed": 1.0}})),
        broken(lambda d: d["once"].update(sysctl={"a": {"missing": True, "failed": True}})),
        broken(
            lambda d: d["once"].update(
                metal={"has_unified_memory": 1, "recommended_max_working_set": 1}
            )
        ),
        broken(
            lambda d: d["once"].update(
                metal={"has_unified_memory": True, "recommended_max_working_set": 1.5}
            )
        ),
        broken(lambda d: d["once"].update(metal={"has_unified_memory": True})),
        broken(lambda d: d["once"].update(find_ollama_service={"service": "s", "reason": "other"})),
        broken(lambda d: d["once"].update(find_ollama_service={"service": 1, "reason": "default"})),
        broken(lambda d: d["once"].update(find_ollama_service={"service": "s"})),
    ],
)
def test_a_malformed_recording_is_a_replay_error(doc):
    with pytest.raises(ReplayError):
        parse_recording(doc)


def test_an_unreadable_recording_file_is_a_replay_error(tmp_path: Path):
    with pytest.raises(ReplayError, match="FileNotFoundError"):
        load_recording(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    with pytest.raises(ReplayError, match="JSONDecodeError"):
        load_recording(tmp_path / "bad.json")
    (tmp_path / "bin.json").write_bytes(b"\xff")
    with pytest.raises(ReplayError, match="UnicodeDecodeError"):
        load_recording(tmp_path / "bin.json")
    (tmp_path / "deep.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    with pytest.raises(ReplayError, match="RecursionError"):
        load_recording(tmp_path / "deep.json")


def test_replay_answers_in_order_and_counts_the_attempts_used():
    r = Recording(
        "win32",
        None,
        None,
        "s",
        which={"nvidia-smi": "C:\\placeholder\\nvidia-smi.exe"},
        sysctl={"a": 3},
        attempts=(ATTEMPT, Attempt(INV, Ran(1, ""), TREE, PS, INV)),
    )
    host = ReplayHost(r)
    assert host.platform == "win32"
    assert host.attempts_used == 0
    assert host.which("nvidia-smi") == "C:\\placeholder\\nvidia-smi.exe"
    assert host.sysctl("a") == 3
    assert host.run(INVENTORY, 2) is INV
    assert host.attempts_used == 1
    assert host.run(APPS, 2) is APP
    assert host.service_tree("s", 2) is TREE
    assert host.api_ps(2) is PS
    assert host.run(INVENTORY, 2) == Ran(None, "")
    assert host.attempts_used == 1
    assert host.run(INVENTORY, 2) is INV
    assert host.run(APPS, 2) == Ran(1, "")
    assert host.attempts_used == 2
    assert host.calls == ["which", "sysctl", "inventory_a", "apps", "service_tree", "api_ps"] + [
        "inventory_b",
        "inventory_a",
        "apps",
    ]


def test_replay_serves_the_third_attempt_from_the_third_recorded():
    third = Ran(0, "0, GPU-y, gpu-0, 100, 20, 80, b\n")
    last = Attempt(third, APP, TREE, PS, Ran(None, ""))
    r = Recording("linux", None, None, "s", attempts=(ATTEMPT, ATTEMPT, last))
    host = ReplayHost(r)
    attempt(host)
    attempt(host)
    assert host.run(INVENTORY, 2) is third
    assert host.attempts_used == 3


def test_replay_refuses_what_the_recording_lacks():
    host = ReplayHost(Recording("linux", None, None, "s", attempts=(ATTEMPT,)))
    for call in (
        lambda: host.which("nvidia-smi"),
        lambda: host.sysctl("a"),
        lambda: host.metal(),
        lambda: host.find_ollama_service("d"),
        lambda: host.run(("nvidia-smi", "--unknown"), 2),
        lambda: host.run(("nvidia-smi",), 2),
    ):
        with pytest.raises(ReplayError):
            call()
    with pytest.raises(ReplayError, match="apps called where inventory_a was due"):
        host.run(APPS, 2)


def test_replay_refuses_a_call_out_of_order_or_past_the_last_attempt():
    host = ReplayHost(Recording("linux", None, None, "s", attempts=(ATTEMPT,)))
    host.run(INVENTORY, 2)
    with pytest.raises(ReplayError, match="service_tree called where apps was due"):
        host.service_tree("s", 2)
    assert host.run(APPS, 2) is APP  # the refused call moved nothing
    host = ReplayHost(Recording("linux", None, None, "s", attempts=(ATTEMPT,)))
    attempt(host)
    with pytest.raises(ReplayError, match="past the last recorded attempt"):
        host.run(INVENTORY, 2)
    # A refused call moves nothing: the count stays, and the next call is refused the same way.
    assert host.attempts_used == 1
    with pytest.raises(ReplayError, match="past the last recorded attempt"):
        host.run(INVENTORY, 2)
    assert host.attempts_used == 1
    assert host.calls.count("inventory_a") == 1


def test_replay_serves_the_once_answers():
    r = Recording(
        "darwin", None, None, "s", metal_recorded=True, metal=None, found=Found(None, "no match")
    )
    host = ReplayHost(r)
    assert host.metal() is None
    assert host.find_ollama_service("d") == Found(None, "no match")
    assert host.calls == ["metal", "find_ollama_service"]


# --- The selection's skeleton (unmarked: M12 is S4b-3's) ------------------------------------------


def nvidia_probe(host, path, deadline):
    assert isinstance(host, ReplayHost)  # the host the measurement was given
    return Measured("nvidia-smi", warnings=(path, str(deadline)))


def apple_probe(host, deadline):
    assert isinstance(host, ReplayHost)
    return Measured("apple-metal", warnings=(str(deadline),))


def selected(platform: str, which: dict, choice: str) -> tuple[Measured, list[str]]:
    host = ReplayHost(Recording(platform, None, None, "s", which=which))
    probe = select(host, choice, nvidia=nvidia_probe, apple=apple_probe)  # type: ignore[arg-type]
    return probe(host, 9.0), host.calls


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_auto_off_darwin_selects_nvidia_when_the_tool_is_on_path(platform):
    m, calls = selected(platform, {"nvidia-smi": "/placeholder/nvidia-smi"}, "auto")
    assert m == Measured("nvidia-smi", warnings=("/placeholder/nvidia-smi", "9.0"))
    assert calls == ["which"]
    m, calls = selected(platform, {"nvidia-smi": None}, "auto")
    assert m == Measured("none")
    assert calls == ["which"]


def test_auto_on_darwin_selects_the_apple_probe_without_asking():
    m, calls = selected("darwin", {}, "auto")
    assert m == Measured("apple-metal", warnings=("9.0",))
    assert calls == []


def test_a_pinned_probe_always_runs():
    m, _ = selected("linux", {"nvidia-smi": None}, "nvidia-smi")
    assert m == unavailable("nvidia-smi not found")
    m, _ = selected("darwin", {"nvidia-smi": "/placeholder/nvidia-smi"}, "nvidia-smi")
    assert m.source == "nvidia-smi"
    m, calls = selected("linux", {}, "apple-metal")
    assert m.source == "apple-metal" and calls == []
    m, calls = selected("linux", {}, "none")
    assert m == Measured("none") and calls == []
