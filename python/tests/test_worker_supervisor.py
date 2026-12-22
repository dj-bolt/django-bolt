"""Unit tests for the runbolt worker supervisor (RSS/lifetime recycling).

These tests drive :class:`django_bolt.workers.WorkerSupervisor` deterministically
through injected fakes (clock, spawn, kill, waitpid, RSS reader) — no real
processes are forked. Real-server behavior is covered by
``integration/test_worker_recycling_integration.py``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest

from django_bolt.management.commands.runbolt import _bind_slot_listener, _ReadinessPipes
from django_bolt.workers import (
    REPLACEMENT_ATTEMPTS,
    REPLACEMENT_RETRY_DELAY,
    WORKER_BOOT_ERROR,
    WorkerSupervisor,
    get_rss_bytes,
)

MIB = 1024 * 1024


class FakeWorkerEnv:
    """Deterministic stand-in for the OS process APIs the supervisor uses.

    Records every spawn and signal into a single ``events`` list so tests can
    assert ordering (e.g. replacement spawned *before* the old worker is
    terminated).
    """

    def __init__(self):
        self.now = 0.0
        self.next_pid = 100
        self.alive: set[int] = set()
        self.exited: list[tuple[int, int]] = []
        self.rss: dict[int, int | None] = {}
        self.events: list[tuple] = []

    def spawn(self, slot: int) -> int:
        pid = self.next_pid
        self.next_pid += 1
        self.alive.add(pid)
        self.events.append(("spawn", slot, pid))
        return pid

    def kill(self, pid: int, signum: int) -> None:
        if pid not in self.alive:
            raise ProcessLookupError(pid)
        self.events.append(("signal", pid, signum))
        if signum == signal.SIGKILL:
            self.exit(pid, -signal.SIGKILL)

    def exit(self, pid: int, status: int = 0) -> None:
        if pid in self.alive:
            self.alive.remove(pid)
            self.exited.append((pid, status))

    def waitpid(self, pid: int, flags: int) -> tuple[int, int]:
        if self.exited:
            return self.exited.pop(0)
        if not self.alive:
            raise ChildProcessError
        return (0, 0)

    def clock(self) -> float:
        return self.now

    def rss_reader(self, pid: int) -> int | None:
        return self.rss.get(pid)

    def signals(self) -> list[tuple[int, int]]:
        return [(pid, signum) for kind, pid, signum in self.events if kind == "signal"]

    def spawns(self) -> list[tuple[int, int]]:
        return [(slot, pid) for kind, slot, pid in self.events if kind == "spawn"]


def make_supervisor(env: FakeWorkerEnv, **kwargs) -> WorkerSupervisor:
    defaults = {
        "processes": 1,
        "spawn": env.spawn,
        "kill": env.kill,
        "waitpid": env.waitpid,
        "rss_reader": env.rss_reader,
        "clock": env.clock,
        "kill_timeout": 10.0,
        "log": lambda _message: None,
    }
    defaults.update(kwargs)
    return WorkerSupervisor(**defaults)


def test_start_spawns_one_worker_per_slot():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, processes=3)
    supervisor.start()
    assert env.spawns() == [(0, 100), (1, 101), (2, 102)]
    assert supervisor.active_worker_count() == 3


def test_rss_over_limit_spawns_replacement_before_terminating_old_worker():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, max_rss_bytes=100 * MIB)
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.rss[old_pid] = 200 * MIB
    supervisor.tick()

    # Replacement forked first (port stays covered via SO_REUSEPORT),
    # SIGTERM to the old worker second.
    assert env.events == [
        ("spawn", 0, old_pid),
        ("spawn", 0, old_pid + 1),
        ("signal", old_pid, signal.SIGTERM),
    ]


def test_rss_under_limit_does_not_recycle():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, max_rss_bytes=100 * MIB)
    supervisor.start()
    env.rss[100] = 50 * MIB
    supervisor.tick()
    assert env.signals() == []
    assert len(env.spawns()) == 1


def test_recycled_worker_exit_is_reaped_without_respawn():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, max_rss_bytes=100 * MIB, respawn_failed=True)
    supervisor.start()
    env.rss[100] = 200 * MIB
    supervisor.tick()

    # Old worker exits gracefully: reaped, no extra spawn beyond the replacement.
    env.exit(100, 0)
    supervisor.tick()
    assert len(env.spawns()) == 2
    assert supervisor.active_worker_count() == 1
    assert not supervisor.has_draining_workers()


def test_draining_worker_gets_sigkill_after_kill_timeout():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, max_rss_bytes=100 * MIB, kill_timeout=10.0)
    supervisor.start()
    env.rss[100] = 200 * MIB
    supervisor.tick()
    assert (100, signal.SIGTERM) in env.signals()

    # Worker refuses to exit: after the kill timeout it is SIGKILLed.
    env.now = 9.0
    supervisor.tick()
    assert (100, signal.SIGKILL) not in env.signals()
    env.now = 11.0
    supervisor.tick()
    assert (100, signal.SIGKILL) in env.signals()


def test_lifetime_exceeded_recycles_worker():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, lifetime_seconds=60.0)
    supervisor.start()

    env.now = 59.0
    supervisor.tick()
    assert env.signals() == []

    env.now = 61.0
    supervisor.tick()
    assert env.spawns() == [(0, 100), (0, 101)]
    assert env.signals() == [(100, signal.SIGTERM)]


@pytest.mark.parametrize(
    ("limits", "age", "rss", "recycled"),
    [
        ({"lifetime_seconds": 60.0}, 59.9, None, False),
        ({"lifetime_seconds": 60.0}, 60.0, None, True),
        ({"max_rss_bytes": 100 * MIB}, 0.0, 100 * MIB, False),
        ({"max_rss_bytes": 100 * MIB}, 0.0, 100 * MIB + 1, True),
    ],
)
def test_a_worker_is_recycled_at_its_lifetime_and_above_its_rss_limit(limits, age, rss, recycled):
    env = FakeWorkerEnv()
    env.now = 1000.0  # The clock of the supervisor does not start at 0.
    supervisor = make_supervisor(env, **limits)
    supervisor.start()

    env.now += age
    env.rss[100] = rss
    supervisor.tick()

    assert env.signals() == ([(100, signal.SIGTERM)] if recycled else [])


def test_a_worker_that_survives_sigkill_gets_one_sigkill_per_kill_timeout():
    env = FakeWorkerEnv()
    signals: list[tuple[int, int]] = []
    # This kill records the signal and the worker stays. FakeWorkerEnv.kill ends the worker on SIGKILL.
    supervisor = make_supervisor(env, kill_timeout=10.0, kill=lambda pid, signum: signals.append((pid, signum)))
    supervisor.start()
    supervisor.request_shutdown()
    supervisor.tick()

    env.now = 10.0
    supervisor.tick()
    supervisor.tick()
    env.now = 19.9
    supervisor.tick()
    assert signals == [(100, signal.SIGTERM), (100, signal.SIGKILL)]
    assert supervisor.has_draining_workers()

    env.now = 20.0
    supervisor.tick()
    assert signals == [(100, signal.SIGTERM), (100, signal.SIGKILL), (100, signal.SIGKILL)]


def test_at_most_one_recycle_per_tick():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, processes=2, max_rss_bytes=100 * MIB)
    supervisor.start()
    env.rss[100] = 200 * MIB
    env.rss[101] = 200 * MIB

    supervisor.tick()
    assert len(env.signals()) == 1

    supervisor.tick()
    assert len(env.signals()) == 2


def test_unexpected_exit_respawns_when_enabled():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, respawn_failed=True)
    supervisor.start()

    env.exit(100, 1)
    supervisor.tick()
    assert env.spawns() == [(0, 100), (0, 101)]
    assert supervisor.active_worker_count() == 1


def test_unexpected_exit_not_respawned_when_disabled():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, respawn_failed=False)
    supervisor.start()

    env.exit(100, 1)
    supervisor.tick()
    assert env.spawns() == [(0, 100)]
    assert supervisor.active_worker_count() == 0


def test_shutdown_terminates_all_workers_and_reaps():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, processes=2)
    supervisor.start()

    supervisor.request_shutdown()
    supervisor.tick()
    assert sorted(env.signals()) == [(100, signal.SIGTERM), (101, signal.SIGTERM)]

    env.exit(100, 0)
    env.exit(101, 0)
    supervisor.tick()
    assert supervisor.active_worker_count() == 0
    assert not supervisor.has_draining_workers()


def test_shutdown_does_not_respawn_exiting_workers():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, respawn_failed=True)
    supervisor.start()

    supervisor.request_shutdown()
    env.exit(100, 0)
    supervisor.tick()
    assert env.spawns() == [(0, 100)]


def test_second_shutdown_request_forces_sigkill():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, kill_timeout=30.0)
    supervisor.start()

    supervisor.request_shutdown()
    supervisor.tick()
    assert env.signals() == [(100, signal.SIGTERM)]

    supervisor.request_shutdown()  # e.g. second Ctrl-C
    supervisor.tick()
    assert (100, signal.SIGKILL) in env.signals()


def test_rss_reader_failure_is_not_a_recycle():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, max_rss_bytes=100 * MIB)
    supervisor.start()
    env.rss[100] = None  # e.g. /proc read failed
    supervisor.tick()
    assert env.signals() == []


@pytest.mark.skipif(sys.platform.startswith("win"), reason="RSS reading is POSIX-only")
def test_get_rss_bytes_reads_own_process():
    rss = get_rss_bytes(os.getpid())
    assert rss is not None
    assert rss > MIB  # a running CPython interpreter is always > 1 MiB resident


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/self/statm is the Linux ground truth")
def test_get_rss_bytes_reads_proc_in_bytes(monkeypatch, tmp_path):
    # No `ps` on the PATH: only the /proc reader can give a value.
    monkeypatch.setenv("PATH", str(tmp_path))

    rss = get_rss_bytes(os.getpid())
    with open("/proc/self/statm") as statm:
        resident_pages = int(statm.read().split()[1])
    expected = resident_pages * os.sysconf("SC_PAGE_SIZE")

    assert rss is not None, "the /proc reader gave no value, and the ps fallback hid it"
    # The two reads are not at the same instant. A wrong unit is off by a factor of 1024.
    assert expected * 0.8 <= rss <= expected * 1.25


@pytest.mark.skipif(sys.platform.startswith("win"), reason="RSS reading is POSIX-only")
def test_get_rss_bytes_follows_the_memory_of_a_process():
    code = "import sys; block = b'x' * (64 * 1024 * 1024); print('ready', flush=True); sys.stdin.read()"
    small = subprocess.Popen(
        [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    large = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert small.stdout.readline() == b"ready\n"
        assert large.stdout.readline() == b"ready\n"
        difference = get_rss_bytes(large.pid) - get_rss_bytes(small.pid)
    finally:
        for process in (small, large):
            process.communicate(b"")

    # The large process holds 64 MiB more. A value in KiB or in pages is far below this range.
    assert 48 * MIB <= difference <= 96 * MIB


def test_get_rss_bytes_returns_none_for_dead_pid():
    # Spawn a child that exits immediately; after wait() reaps it, the PID is gone.
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert get_rss_bytes(child.pid) is None


def _spawn_then_exit(env: FakeWorkerEnv, status: int):
    def spawn(slot: int) -> int:
        pid = env.spawn(slot)
        env.exit(pid, status)
        return pid

    return spawn


def test_run_fails_when_every_worker_exits_with_an_error():
    """A process manager must see the failure, for example ``Restart=on-failure`` in systemd."""
    env = FakeWorkerEnv()
    exit_code_1 = 1 << 8  # the wait status of a process that called exit(1)
    supervisor = make_supervisor(env, processes=2, spawn=_spawn_then_exit(env, exit_code_1), check_interval=0.01)

    assert supervisor.run() == 1


def test_run_succeeds_when_the_workers_exit_cleanly_on_their_own():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, processes=2, spawn=_spawn_then_exit(env, 0), check_interval=0.01)

    assert supervisor.run() == 0


def test_run_succeeds_after_a_requested_shutdown():
    env = FakeWorkerEnv()

    def kill_then_exit(pid: int, signum: int) -> None:
        env.kill(pid, signum)
        env.exit(pid, 1 << 8)

    supervisor = make_supervisor(env, processes=2, kill=kill_then_exit, check_interval=0.01)
    supervisor.request_shutdown()

    assert supervisor.run() == 0


def test_run_succeeds_when_a_shutdown_follows_a_worker_failure():
    """A stop request after a worker failed is a clean stop, for example ``systemctl stop``."""
    env = FakeWorkerEnv()
    exit_code_1 = 1 << 8
    supervisor: WorkerSupervisor | None = None

    def spawn(slot: int) -> int:
        pid = env.spawn(slot)
        if slot == 0:
            env.exit(pid, exit_code_1)
        return pid

    def kill_then_exit(pid: int, signum: int) -> None:
        env.kill(pid, signum)
        env.exit(pid, 0)

    def log(message: str) -> None:
        # The supervisor logs the failure of slot 0, then the stop request arrives.
        if "exited unexpectedly" in message:
            supervisor.request_shutdown()

    supervisor = make_supervisor(env, processes=2, spawn=spawn, kill=kill_then_exit, log=log, check_interval=0.01)

    assert supervisor.run() == 0


def _spawn_until(env: FakeWorkerEnv, count: int):
    """Spawn ``count`` workers, then fail, as runbolt does when a pool of the parent does not close."""

    def spawn(slot: int) -> int:
        if len(env.spawns()) == count:
            raise RuntimeError("a pool of the parent did not close")
        return env.spawn(slot)

    return spawn


def _kill_then_exit(env: FakeWorkerEnv):
    def kill(pid: int, signum: int) -> None:
        env.kill(pid, signum)
        env.exit(pid, 0)

    return kill


def test_a_failed_spawn_at_start_stops_the_workers_that_run():
    """The parent exits with the error. A worker that it leaves behind serves with no supervisor."""
    env = FakeWorkerEnv()
    supervisor = make_supervisor(
        env, processes=2, spawn=_spawn_until(env, 1), kill=_kill_then_exit(env), check_interval=0.01
    )

    with pytest.raises(RuntimeError, match="did not close"):
        supervisor.run()

    assert env.signals() == [(100, signal.SIGTERM)]
    assert not env.alive


def test_a_failed_spawn_of_a_replacement_stops_the_old_worker():
    """A recycle spawns the replacement first. When that spawn fails, the old worker must still stop."""
    env = FakeWorkerEnv()
    supervisor = make_supervisor(
        env, max_rss_bytes=100 * MIB, spawn=_spawn_until(env, 1), kill=_kill_then_exit(env), check_interval=0.01
    )
    env.rss[100] = 200 * MIB

    with pytest.raises(RuntimeError, match="did not close"):
        supervisor.run()

    assert env.signals() == [(100, signal.SIGTERM)]
    assert not env.alive


def test_a_replaced_worker_serves_until_its_replacement_does():
    env = FakeWorkerEnv()
    ready: set[int] = set()
    supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=ready.__contains__, ready_timeout=30.0)
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.now = 61.0
    supervisor.tick()
    new_pid = env.spawns()[1][1]
    env.now = 62.0
    supervisor.tick()
    # The replacement boots: the old worker still serves.
    assert env.signals() == []

    ready.add(new_pid)
    supervisor.tick()
    assert env.signals() == [(old_pid, signal.SIGTERM)]
    assert supervisor.active_worker_count() == 1


def test_a_replacement_that_stalls_is_stopped_and_the_old_worker_keeps_serving():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=lambda _pid: False, ready_timeout=30.0)
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.now = 61.0
    supervisor.tick()
    stalled = env.spawns()[1][1]
    env.now = 90.0
    supervisor.tick()
    assert env.signals() == []
    env.now = 91.0
    supervisor.tick()
    # The late replacement stops; the old worker is not signalled.
    assert env.signals() == [(stalled, signal.SIGTERM)]
    assert old_pid in env.alive


def test_a_replacement_that_fails_to_boot_leaves_the_old_worker_serving():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(
        env, lifetime_seconds=60.0, is_ready=lambda _pid: False, respawn_failed=True, ready_timeout=30.0
    )
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.now = 61.0
    supervisor.tick()
    failed = env.spawns()[1][1]
    # A boot error of a replacement does not stop the server: the old worker serves.
    env.exit(failed, WORKER_BOOT_ERROR << 8)
    supervisor.tick()
    assert env.signals() == []
    assert old_pid in env.alive
    assert supervisor.active_worker_count() == 1


def test_a_new_replacement_is_tried_before_the_old_worker_is_retired():
    env = FakeWorkerEnv()
    ready: set[int] = set()
    supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=ready.__contains__, ready_timeout=30.0)
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.now = 61.0
    supervisor.tick()
    env.exit(env.spawns()[1][1], 1 << 8)
    supervisor.tick()
    # The pause before the next try.
    assert len(env.spawns()) == 2
    env.now = 61.0 + REPLACEMENT_RETRY_DELAY
    supervisor.tick()
    retry = env.spawns()[2][1]
    assert env.spawns()[2][0] == 0
    assert env.signals() == []

    ready.add(retry)
    supervisor.tick()
    assert env.signals() == [(old_pid, signal.SIGTERM)]
    assert supervisor.active_worker_count() == 1


def test_replacements_are_bounded_then_the_old_worker_is_kept_for_a_while():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=lambda _pid: False, ready_timeout=30.0)
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.now = 61.0
    supervisor.tick()
    for attempt in range(REPLACEMENT_ATTEMPTS):
        env.exit(env.spawns()[-1][1], 1 << 8)
        supervisor.tick()
        env.now += REPLACEMENT_RETRY_DELAY * 2**attempt
        supervisor.tick()
    assert len(env.spawns()) == 1 + REPLACEMENT_ATTEMPTS
    # No more tries until ready_timeout has passed; the old worker serves.
    for _ in range(5):
        env.now += 1.0
        supervisor.tick()
    assert len(env.spawns()) == 1 + REPLACEMENT_ATTEMPTS
    assert env.signals() == []
    assert old_pid in env.alive
    env.now += 30.0
    supervisor.tick()
    assert len(env.spawns()) == 2 + REPLACEMENT_ATTEMPTS


def test_the_readiness_of_each_reaped_worker_is_forgotten():
    """A pid the kernel gives again after a reap starts with no readiness."""
    env = FakeWorkerEnv()
    forgotten: list[int] = []
    supervisor = make_supervisor(
        env, lifetime_seconds=60.0, is_ready=lambda _pid: False, forget=forgotten.append, ready_timeout=30.0
    )
    supervisor.start()
    env.now = 61.0
    supervisor.tick()
    failed = env.spawns()[1][1]
    env.exit(failed, 1 << 8)
    supervisor.tick()
    assert forgotten == [failed]


def test_one_replacement_at_a_time():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, processes=2, lifetime_seconds=60.0, is_ready=lambda _pid: False)
    supervisor.start()

    env.now = 61.0
    supervisor.tick()
    supervisor.tick()
    supervisor.tick()
    # Both workers are past their lifetime, but the second waits for the first replacement.
    assert len(env.spawns()) == 3


def test_shutdown_stops_a_replaced_worker_that_still_serves():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=lambda _pid: False)
    supervisor.start()
    old_pid = env.spawns()[0][1]
    env.now = 61.0
    supervisor.tick()
    new_pid = env.spawns()[1][1]

    supervisor.request_shutdown()
    supervisor.tick()

    assert sorted(env.signals()) == sorted([(old_pid, signal.SIGTERM), (new_pid, signal.SIGTERM)])
    assert supervisor._replacement is None


@pytest.mark.parametrize(
    ("ready_at", "checked_at", "stopped"),
    [
        # Seen serving before its deadline (91): the old worker stops.
        (90.9, 90.99, "incumbent"),
        (91.0, 91.0, "incumbent"),
        # Serving only after its deadline, whenever it is seen: it stops.
        (91.1, 91.25, "candidate"),
        (91.5, 92.0, "candidate"),
        (92.0, 91.25, "candidate"),
    ],
)
def test_a_replacement_must_be_seen_serving_by_its_deadline(ready_at, checked_at, stopped):
    env = FakeWorkerEnv()
    supervisor = make_supervisor(
        env, lifetime_seconds=60.0, is_ready=lambda _pid: env.now >= ready_at, ready_timeout=30.0
    )
    supervisor.start()
    env.now = 61.0
    supervisor.tick()
    incumbent, candidate = env.spawns()[0][1], env.spawns()[1][1]
    env.now = 90.5
    supervisor.tick()
    assert env.signals() == []
    env.now = checked_at
    supervisor.tick()
    expected = incumbent if stopped == "incumbent" else candidate
    assert env.signals() == [(expected, signal.SIGTERM)]


def test_the_supervisor_wakes_at_a_replacements_deadline():
    env = FakeWorkerEnv()
    supervisor = make_supervisor(
        env, lifetime_seconds=60.0, is_ready=lambda _pid: False, ready_timeout=30.0, check_interval=1.0
    )
    supervisor.start()
    assert supervisor._next_wait() == 1.0
    env.now = 61.0
    supervisor.tick()
    env.now = 90.6
    assert supervisor._next_wait() == pytest.approx(0.4)
    env.now = 91.5
    assert supervisor._next_wait() == 0.0


def test_every_worker_is_read_for_readiness_on_each_pass():
    """What an initial or respawned worker signals is consumed, not left in its pipe."""
    env = FakeWorkerEnv()
    asked: list[int] = []

    def is_ready(pid: int) -> bool:
        asked.append(pid)
        return False

    supervisor = make_supervisor(env, processes=2, is_ready=is_ready, respawn_failed=True)
    supervisor.start()
    supervisor.tick()
    assert sorted(asked) == [100, 101]
    env.exit(100, 1 << 8)
    asked.clear()
    supervisor.tick()
    respawned = env.spawns()[-1][1]
    supervisor.tick()
    assert respawned in asked
    assert 101 in asked
    assert 100 not in asked


def test_a_replacement_signalling_while_a_pass_crosses_its_deadline_stops():
    """The pass reads no byte at 90.99. Then the supervisor loses the CPU, and
    the replacement signals at 91.1, after its deadline (91). A pass reads
    once, so that late byte does not retire the old worker."""
    env = FakeWorkerEnv()
    reads: list[tuple[int, float]] = []

    def is_ready(pid: int) -> bool:
        if pid != 101 or env.now < 90.99:
            return False
        reads.append((pid, env.now))
        if len(reads) == 2:
            env.now = 91.1
            return True
        return env.now >= 91.1

    supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=is_ready, ready_timeout=30.0)
    supervisor.start()
    env.now = 61.0
    supervisor.tick()
    incumbent, candidate = env.spawns()[0][1], env.spawns()[1][1]
    env.now = 90.99
    supervisor.tick()
    assert reads == [(candidate, 90.99)]
    assert env.signals() == []
    env.now = 91.25
    supervisor.tick()
    assert env.signals() == [(candidate, signal.SIGTERM)]
    assert incumbent in supervisor._workers


@pytest.mark.parametrize("crosses", [False, True])
def test_a_readiness_byte_counts_only_if_read_before_the_deadline(crosses):
    """With a real pipe. In time: the byte is there at the pass's read and the
    old worker retires. Crossing: the byte is written once the clock is past
    the deadline, and the replacement stops."""
    env = FakeWorkerEnv()
    pipes = _ReadinessPipes()
    read_end, write_end = pipes.open()
    writer = os.dup(write_end)
    pipes.watch(101, read_end, write_end)
    reads: list[tuple[int, float]] = []

    def observe(pid: int) -> bool:
        if pid == 101 and env.now >= 90.99:
            reads.append((pid, env.now))
            if not crosses and len(reads) == 1:
                os.write(writer, b"1")
            if crosses and len(reads) == 2:
                env.now = 91.1
                os.write(writer, b"1")
        return pipes.is_ready(pid)

    try:
        supervisor = make_supervisor(env, lifetime_seconds=60.0, is_ready=observe, ready_timeout=30.0)
        supervisor.start()
        env.now = 61.0
        supervisor.tick()
        incumbent, candidate = env.spawns()[0][1], env.spawns()[1][1]
        env.now = 90.99
        supervisor.tick()
        if crosses:
            env.now = 91.25
            supervisor.tick()
        expected = candidate if crosses else incumbent
        assert env.signals() == [(expected, signal.SIGTERM)]
    finally:
        os.close(writer)
        pipes.forget(101)
    assert pipes.open_count() == 0


def test_each_worker_is_read_once_per_pass():
    env = FakeWorkerEnv()
    asked: list[int] = []

    def is_ready(pid: int) -> bool:
        asked.append(pid)
        return False

    supervisor = make_supervisor(env, processes=2, lifetime_seconds=60.0, is_ready=is_ready, ready_timeout=30.0)
    supervisor.start()
    env.now = 61.0
    supervisor.tick()
    asked.clear()
    env.now = 62.0
    supervisor.tick()
    assert sorted(asked) == sorted(set(asked))
    assert len(asked) == len(supervisor._workers)


def test_a_forked_worker_closes_the_read_ends_it_inherits():
    pipes = _ReadinessPipes()
    writers = []
    for pid in (100, 101, 102):
        read_end, write_end = pipes.open()
        writers.append(os.dup(write_end))
        pipes.watch(pid, read_end, write_end)
    inherited = list(pipes._pipes.values())
    child = os.fork()
    if child == 0:
        pipes.close_inherited()
        still_open = 0
        for fd in inherited:
            try:
                os.fstat(fd)
                still_open += 1
            except OSError:
                pass
        os._exit(still_open)
    _, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    # The supervisor's own read ends are untouched.
    assert pipes.open_count() == 3
    for writer in writers:
        os.close(writer)
    for pid in (100, 101, 102):
        pipes.forget(pid)


def test_readiness_pipes_tell_a_serving_worker_from_one_that_exited():
    pipes = _ReadinessPipes()
    serving_read, serving_write = pipes.open()
    serving_writer = os.dup(serving_write)
    pipes.watch(1, serving_read, serving_write)
    exited_read, exited_write = pipes.open()
    pipes.watch(2, exited_read, exited_write)

    assert pipes.is_ready(1) is False
    os.write(serving_writer, b"1")
    os.close(serving_writer)
    assert pipes.is_ready(1) is True
    assert pipes.is_ready(1) is True
    # Every write end is closed and no byte came: the worker exited first.
    assert pipes.is_ready(2) is False
    assert pipes.is_ready(3) is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Counts descriptors in /proc.")
def test_readiness_pipes_forget_a_reaped_pid_and_stay_bounded():
    pipes = _ReadinessPipes()
    fds_before = len(os.listdir("/proc/self/fd"))
    for _cycle in range(200):
        read_end, write_end = pipes.open()
        writer = os.dup(write_end)
        pipes.watch(7, read_end, write_end)
        os.write(writer, b"1")
        os.close(writer)
        assert pipes.is_ready(7) is True
        pipes.forget(7)
        # The same pid again, from a new process that has not served yet.
        read_end, write_end = pipes.open()
        writer = os.dup(write_end)
        pipes.watch(7, read_end, write_end)
        assert pipes.is_ready(7) is False
        os.close(writer)
        pipes.forget(7)
    # Initial workers that are never polled: closed when reaped.
    for pid in range(100, 110):
        pipes.watch(pid, *pipes.open())
    assert pipes.open_count() == 10
    for pid in range(100, 110):
        pipes.forget(pid)
    assert pipes.open_count() == 0
    assert len(os.listdir("/proc/self/fd")) == fds_before


@pytest.mark.parametrize(
    ("host", "family", "address"),
    [
        ("127.0.0.1", "AF_INET", "127.0.0.1"),
        ("localhost", "AF_INET", "127.0.0.1"),
        ("[::1]", "AF_INET6", "::1"),
        ("::1", "AF_INET6", "::1"),
    ],
)
def test_a_slot_socket_binds_the_host_as_a_worker_does(host, family, address):
    try:
        listener = _bind_slot_listener(host, 0, 16)
    except OSError as exc:
        if family == "AF_INET6":
            pytest.skip(f"no IPv6 here: {exc}")
        raise
    try:
        assert listener.family.name == family
        assert listener.getsockname()[0] == address
        assert listener.get_inheritable()
    finally:
        listener.close()


@pytest.mark.parametrize("host", ["[localhost]", "[127.0.0.1]", "no-such-host.invalid"])
def test_a_slot_socket_refuses_a_host_a_worker_refuses(host):
    with pytest.raises(OSError, match="cannot resolve host"):
        _bind_slot_listener(host, 0, 16)


def test_a_slot_left_without_a_worker_is_released():
    env = FakeWorkerEnv()
    released: list[int] = []
    supervisor = make_supervisor(env, processes=2, release_slot=released.append)
    supervisor.start()
    first, second = (pid for _slot, pid in env.spawns())

    env.exit(second, 1 << 8)
    supervisor.tick()

    assert released == [1]


def test_shutdown_releases_the_socket_of_each_slot():
    env = FakeWorkerEnv()
    released: list[int] = []
    supervisor = make_supervisor(env, processes=3, release_slot=released.append)
    supervisor.start()

    supervisor.request_shutdown()
    supervisor.tick()
    supervisor.tick()

    assert sorted(released) == [0, 1, 2]


def test_a_slot_whose_worker_is_replaced_keeps_its_socket():
    env = FakeWorkerEnv()
    released: list[int] = []
    supervisor = make_supervisor(
        env, lifetime_seconds=60.0, respawn_failed=True, is_ready=lambda _pid: True, release_slot=released.append
    )
    supervisor.start()
    old_pid = env.spawns()[0][1]

    env.now = 61.0
    supervisor.tick()
    supervisor.tick()
    env.exit(old_pid)
    supervisor.tick()
    env.exit(env.spawns()[1][1], 1 << 8)
    supervisor.tick()

    assert released == []
