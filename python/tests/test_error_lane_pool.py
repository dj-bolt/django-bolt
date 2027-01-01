"""Tests for the authoritative Rust native request-lane scheduler."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading

import pytest

from django_bolt import _core, concurrency


def _run_subprocess(code: str, env_overrides: dict[str, str]) -> str:
    env = os.environ.copy()
    env.update(env_overrides)
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (
        f"Subprocess failed (exit {result.returncode})\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
    return result.stdout


def test_lane_stats_exposes_scheduler_counters():
    stats = _core.lane_stats()
    expected_keys = {
        "capacity",
        "max_waiters",
        "live",
        "idle",
        "pending_spawns",
        "waiting",
        "waiting_entries",
        "spawned_total",
        "peak_live_plus_spawning",
        "peak_waiting",
        "rejected_queue_full",
        "wake_transfers",
        "stopping",
        "coordinator_running",
    }
    assert expected_keys.issubset(stats)
    assert stats["capacity"] >= 1
    assert stats["max_waiters"] >= 1
    assert stats["live"] + stats["pending_spawns"] <= stats["capacity"]


def test_global_native_lane_bound_fifo_and_responsiveness():
    """Verify actual native lane count, FIFO order, and responsive loop under contention."""
    code = r"""
import asyncio
import threading
from django_bolt import _core, concurrency

async def main():
    loop = asyncio.get_running_loop()
    started = asyncio.Queue()
    gates = [threading.Event() for _ in range(6)]
    order = []
    lock = threading.Lock()
    active = 0
    peak_active = 0

    def work(idx):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            order.append(idx)
        loop.call_soon_threadsafe(started.put_nowait, idx)
        try:
            assert gates[idx].wait(10)
        finally:
            with lock:
                active -= 1
        return idx

    tasks = []
    # Fill capacity=2 first.
    for idx in range(2):
        tasks.append(asyncio.create_task(concurrency._run_on_error_lane(work, idx)))
    await asyncio.wait_for(started.get(), 5)
    await asyncio.wait_for(started.get(), 5)

    # Queue 4 more callers deterministically in FIFO order (2, 3, 4, 5).
    for idx in range(2, 6):
        before = _core.lane_stats()["waiting"]
        tasks.append(asyncio.create_task(concurrency._run_on_error_lane(work, idx)))
        while _core.lane_stats()["waiting"] != before + 1:
            await asyncio.sleep(0)

    # Event loop stays responsive while callers wait for native lanes.
    tick = loop.create_future()
    loop.call_soon(tick.set_result, True)
    assert await asyncio.wait_for(tick, 5)
    assert started.empty()

    stats = _core.lane_stats()
    assert stats["capacity"] == 2
    assert stats["live"] + stats["pending_spawns"] == 2
    assert stats["peak_live_plus_spawning"] == 2
    assert stats["waiting"] == 4

    # Release one at a time and assert FIFO handoff.
    for idx in range(6):
        gates[idx].set()
        if idx < 4:
            next_idx = await asyncio.wait_for(started.get(), 5)
            assert next_idx == idx + 2, f"expected {idx + 2}, got {next_idx}"

    results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert results == list(range(6))
    assert peak_active == 2
    assert set(order[:2]) == {0, 1}
    assert order[2:] == [2, 3, 4, 5]

    final_stats = _core.lane_stats()
    assert final_stats["peak_live_plus_spawning"] == 2
    assert final_stats["spawned_total"] == 2
    assert final_stats["waiting"] == 0
    _core.stop_idle_lanes()

asyncio.run(main())
"""
    _run_subprocess(
        code,
        {"DJANGO_BOLT_MAX_LANES": "2", "DJANGO_BOLT_MAX_LANE_WAITERS": "16"},
    )


def test_cancel_waiter_skips_lane_and_cancel_running_retains_lane():
    """Waiting cancellation frees the queue slot; running cancellation keeps ownership."""
    code = r"""
import asyncio
import threading
from django_bolt import _core, concurrency

async def main():
    loop = asyncio.get_running_loop()
    first_started = asyncio.Event()
    first_release = threading.Event()
    second_started = asyncio.Event()
    third_started = asyncio.Event()
    ran = []

    def first():
        loop.call_soon_threadsafe(first_started.set)
        assert first_release.wait(10)
        raise ValueError("late failure after cancel")

    def second():
        ran.append("second")
        loop.call_soon_threadsafe(second_started.set)

    def third():
        ran.append("third")
        loop.call_soon_threadsafe(third_started.set)
        return threading.get_ident()

    running = asyncio.create_task(concurrency._run_on_error_lane(first))
    await asyncio.wait_for(first_started.wait(), 5)

    waiting = asyncio.create_task(concurrency._run_on_error_lane(second))
    while _core.lane_stats()["waiting"] != 1:
        await asyncio.sleep(0)

    successor = asyncio.create_task(concurrency._run_on_error_lane(third))
    while _core.lane_stats()["waiting"] != 2:
        await asyncio.sleep(0)

    # Cancel waiting task; queue slot must drop immediately without running second().
    waiting.cancel()
    try:
        await waiting
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("waiting task should have raised CancelledError")
    assert _core.lane_stats()["waiting"] == 1

    # Cancel running task; first() keeps exclusive ownership until it finishes.
    running.cancel()
    try:
        await running
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("running task should have raised CancelledError")
    assert not third_started.is_set()
    assert not successor.done()

    # Release first(); third() runs on the single lane and second() never ran.
    first_release.set()
    await asyncio.wait_for(successor, 5)
    assert third_started.is_set()
    assert ran == ["third"]
    assert _core.lane_stats()["peak_live_plus_spawning"] == 1
    assert _core.lane_stats()["waiting"] == 0
    _core.stop_idle_lanes()

asyncio.run(main())
"""
    _run_subprocess(
        code,
        {"DJANGO_BOLT_MAX_LANES": "1", "DJANGO_BOLT_MAX_LANE_WAITERS": "8"},
    )


def test_mixed_ordinary_requests_and_formatters_share_global_bound_and_overload_returns_503():
    """Ordinary sync middleware requests and formatters share capacity; overload returns HTTP 503."""
    code = r"""
import asyncio
import threading
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY="test-secret",
        INSTALLED_APPS=[],
        MIDDLEWARE=[],
        DATABASES={},
        ALLOWED_HOSTS=["*"],
    )
    django.setup()

from django_bolt import BoltAPI, _core, concurrency
from django_bolt.middleware import DjangoMiddlewareStack
from django_bolt.testing import TestClient

class PassThrough:
    def __init__(self, get_response):
        self.get_response = get_response
    def __call__(self, request):
        return self.get_response(request)

entered = threading.Event()
release = threading.Event()
api = BoltAPI(middleware=[DjangoMiddlewareStack([PassThrough])])

@api.get("/block")
def block():
    entered.set()
    assert release.wait(10)
    return {"lane": threading.get_ident()}

@api.get("/fast")
def fast():
    return {"lane": threading.get_ident()}

with TestClient(api) as client:
    results = {}

    def run_req(name, path):
        results[name] = client.get(path)

    # Occupy the single native lane with an ordinary sync middleware request.
    t0 = threading.Thread(target=run_req, args=("blocking", "/block"))
    t0.start()
    assert entered.wait(5)

    # Enqueue 1 waiter (fills DJANGO_BOLT_MAX_LANE_WAITERS=1).
    t1 = threading.Thread(target=run_req, args=("queued", "/fast"))
    t1.start()
    while _core.lane_stats()["waiting"] != 1:
        pass

    # Formatter request hits the exact same queue limit and raises LaneQueueFullError.
    async def try_formatter():
        try:
            await concurrency._run_on_error_lane(int)
        except _core.LaneQueueFullError:
            return "full"
        raise AssertionError("expected LaneQueueFullError")

    assert asyncio.run(try_formatter()) == "full"

    # Ordinary request overload returns HTTP 503 with Retry-After, not HTTP 500.
    overload = client.get("/fast")
    assert overload.status_code == 503, f"expected 503, got {overload.status_code}: {overload.text}"
    assert overload.headers.get("retry-after") == "1"
    assert "request lane queue is full" in overload.json()["detail"]

    stats = _core.lane_stats()
    assert stats["peak_live_plus_spawning"] == 1
    assert stats["rejected_queue_full"] == 2

    release.set()
    t0.join(timeout=10)
    t1.join(timeout=10)
    assert results["blocking"].status_code == 200
    assert results["queued"].status_code == 200
    assert results["blocking"].json()["lane"] == results["queued"].json()["lane"]
"""
    _run_subprocess(
        code,
        {"DJANGO_BOLT_MAX_LANES": "1", "DJANGO_BOLT_MAX_LANE_WAITERS": "1"},
    )


def test_multiple_event_loops_share_global_capacity():
    """Separate asyncio event loops share the same Rust capacity limit."""
    code = r"""
import asyncio
import threading
from django_bolt import _core, concurrency

started = threading.Event()
release = threading.Event()
second_entered = threading.Event()
active = 0
peak = 0
lock = threading.Lock()
loop_results = {}

def hold(label):
    global active, peak
    with lock:
        active += 1
        peak = max(peak, active)
    if label == "first":
        started.set()
        assert release.wait(10)
    else:
        second_entered.set()
    with lock:
        active -= 1
    return threading.get_ident()

def run_loop(label):
    async def runner():
        return await concurrency._run_on_error_lane(hold, label)
    loop_results[label] = asyncio.run(runner())

t1 = threading.Thread(target=run_loop, args=("first",))
t1.start()
assert started.wait(5)

t2 = threading.Thread(target=run_loop, args=("second",))
t2.start()
while _core.lane_stats()["waiting"] != 1:
    pass

assert not second_entered.is_set()
assert _core.lane_stats()["peak_live_plus_spawning"] == 1

release.set()
t1.join(timeout=10)
t2.join(timeout=10)

assert second_entered.is_set()
assert peak == 1
assert loop_results["first"] == loop_results["second"]
assert _core.lane_stats()["spawned_total"] == 1
_core.stop_idle_lanes()
"""
    _run_subprocess(
        code,
        {"DJANGO_BOLT_MAX_LANES": "1", "DJANGO_BOLT_MAX_LANE_WAITERS": "4"},
    )


def test_exception_recovery_and_lane_reuse():
    async def scenario():
        def fail():
            raise ValueError("formatter failed")

        with pytest.raises(ValueError, match="formatter failed"):
            await concurrency._run_on_error_lane(fail)
        first = await asyncio.wait_for(concurrency._run_on_error_lane(threading.get_ident), 5)
        second = await asyncio.wait_for(concurrency._run_on_error_lane(threading.get_ident), 5)
        assert first == second
        _core.stop_idle_lanes()

    asyncio.run(scenario())


def test_submission_failure_releases_lane_cleanly():
    """A real formatter-lane admission failure (queue full) cleans up, and a
    later submission succeeds after capacity returns.

    This drives the native admission rejection instead of replacing
    ``_core.RequestLane`` with a fake, so it exercises the real reservation
    cleanup path and asserts no reservation is left behind.
    """
    code = r"""
import asyncio
import threading

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY="test-secret",
        INSTALLED_APPS=[],
        MIDDLEWARE=[],
        DATABASES={},
        ALLOWED_HOSTS=["*"],
    )
    django.setup()

from django_bolt import BoltAPI, _core, concurrency
from django_bolt.middleware import DjangoMiddlewareStack
from django_bolt.testing import TestClient

class PassThrough:
    def __init__(self, get_response):
        self.get_response = get_response
    def __call__(self, request):
        return self.get_response(request)

entered = threading.Event()
release = threading.Event()
api = BoltAPI(middleware=[DjangoMiddlewareStack([PassThrough])])

@api.get("/block")
def block():
    entered.set()
    assert release.wait(10)
    return {"ok": True}

@api.get("/fast")
def fast():
    return {"ok": True}

with TestClient(api) as client:
    t0 = threading.Thread(target=lambda: client.get("/block"), daemon=True)
    t0.start()
    assert entered.wait(5)

    # Fill the single waiter slot so the next native admission is rejected.
    t1 = threading.Thread(target=lambda: client.get("/fast"), daemon=True)
    t1.start()
    while _core.lane_stats()["waiting"] != 1:
        pass

    # Real native submission failure on the formatter lane: the shared queue is
    # full, so _run_on_error_lane raises LaneQueueFullError from the Rust core.
    async def try_submit():
        try:
            await concurrency._run_on_error_lane(int)
        except _core.LaneQueueFullError:
            return "full"
        raise AssertionError("expected LaneQueueFullError")

    assert asyncio.run(try_submit()) == "full"

    # Capacity returns and the failed admission left no reservation behind.
    release.set()
    t0.join(timeout=10)
    t1.join(timeout=10)
    stats = _core.lane_stats()
    assert stats["waiting"] == 0, stats
    assert stats["rejected_queue_full"] >= 1
    assert asyncio.run(concurrency._run_on_error_lane(int)) == 0
    _core.stop_idle_lanes()
"""
    _run_subprocess(
        code,
        {"DJANGO_BOLT_MAX_LANES": "1", "DJANGO_BOLT_MAX_LANE_WAITERS": "1"},
    )
