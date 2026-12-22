"""Worker process supervision for ``runbolt``.

Long-running Python servers accumulate resident memory (leaky C extensions,
allocator fragmentation, unbounded caches). Traditional servers work around
this with ``max_requests``-style restarts; request count is only a proxy for
memory, so — like Granian — django-bolt recycles workers on the actual
symptoms instead:

- ``max_rss_bytes``: recycle a worker once its resident set size exceeds a
  threshold (the primary defense against slow memory leaks).
- ``lifetime_seconds``: recycle workers after a wall-clock lifetime.
- ``respawn_failed``: replace workers that exit unexpectedly. A worker that
  exits with ``WORKER_BOOT_ERROR`` did not start to serve. A replacement
  fails the same way, so the supervisor stops all workers instead.

Recycling is *graceful and ready-first*: a replacement worker is forked, and
the old worker receives SIGTERM only once the replacement serves
(``is_ready``). A replacement that exits first, or is not seen serving within
``ready_timeout`` seconds, is stopped, and the old worker keeps serving. The
supervisor tries up to ``REPLACEMENT_ATTEMPTS`` replacements, with a pause
before each, and then waits ``ready_timeout`` seconds.

runbolt binds one SO_REUSEPORT socket for each slot, and the replacement
serves the socket of its slot. Thus the connections in the queue of that
socket are not reset when the old worker stops.

On SIGTERM the worker stops accepting connections, serves the ones it
accepted, closes WebSocket connections with code 1012 (Service Restart) so
clients reconnect to a healthy worker, finishes in-flight requests, and
exits. A worker that has not exited after ``kill_timeout`` seconds is
SIGKILLed.

All OS interactions (spawn, kill, waitpid, RSS reading, clock, sleep) are
injectable for deterministic unit testing.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

MIB = 1024 * 1024

DEFAULT_KILL_TIMEOUT = 30.0
DEFAULT_CHECK_INTERVAL = 1.0
DEFAULT_READY_TIMEOUT = 60.0
# Replacements tried for one recycle before the old worker is kept for a
# while, and the pause before each new try (doubled each time).
REPLACEMENT_ATTEMPTS = 3
REPLACEMENT_RETRY_DELAY = 1.0

# Exit status of a worker that stopped before it listened on the port.
# gunicorn uses the same value for "Worker failed to boot".
WORKER_BOOT_ERROR = 3


def get_rss_bytes(pid: int) -> int | None:
    """Return the resident set size of *pid* in bytes, or None if unreadable.

    Reads ``/proc/<pid>/status`` (Linux) and falls back to ``ps -o rss=``
    (macOS/BSD). Returns None for dead PIDs or unsupported platforms.
    """
    try:
        with open(f"/proc/{pid}/status", "rb") as status_file:
            for line in status_file:
                if line.startswith(b"VmRSS:"):
                    return int(line.split()[1]) * 1024  # VmRSS is in KiB
    except (OSError, ValueError, IndexError):
        pass

    try:
        result = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        value = result.stdout.strip()
        if result.returncode == 0 and value:
            return int(value) * 1024  # ps reports RSS in KiB
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    return None


@dataclass
class _Worker:
    slot: int
    pid: int
    started_at: float
    # No recycle before this time: its replacements failed.
    recycle_after: float = 0.0


@dataclass
class _Replacement:
    """A recycle in progress: the worker that serves until a replacement does."""

    incumbent: int
    slot: int
    reason: str
    attempt: int = 0
    # The replacement that boots, and its deadline to serve.
    candidate: int | None = None
    deadline: float = 0.0
    # When no replacement boots: the time to try the next one.
    retry_at: float = 0.0


class WorkerSupervisor:
    """Supervises forked worker processes: recycling, respawn, shutdown.

    The supervisor owns the parent process main loop. ``spawn(slot)`` must
    fork a worker for the given slot and return its PID (in the parent).
    Call :meth:`request_shutdown` from a signal handler to begin graceful
    shutdown; a second call escalates to SIGKILL.
    """

    def __init__(
        self,
        *,
        processes: int,
        spawn: Callable[[int], int],
        max_rss_bytes: int | None = None,
        lifetime_seconds: float | None = None,
        respawn_failed: bool = False,
        kill_timeout: float = DEFAULT_KILL_TIMEOUT,
        is_ready: Callable[[int], bool] | None = None,
        forget: Callable[[int], None] | None = None,
        release_slot: Callable[[int], None] | None = None,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        check_interval: float = DEFAULT_CHECK_INTERVAL,
        kill: Callable[[int, int], None] = os.kill,
        waitpid: Callable[[int, int], tuple[int, int]] = os.waitpid,
        rss_reader: Callable[[int], int | None] = get_rss_bytes,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = print,
    ) -> None:
        self.processes = processes
        self.max_rss_bytes = max_rss_bytes
        self.lifetime_seconds = lifetime_seconds
        self.respawn_failed = respawn_failed
        self.kill_timeout = kill_timeout
        self.ready_timeout = ready_timeout
        self.check_interval = check_interval

        self._spawn = spawn
        self._is_ready = is_ready
        self._forget = forget
        self._release_slot = release_slot
        self._kill = kill
        self._waitpid = waitpid
        self._rss_reader = rss_reader
        self._clock = clock
        self._log = log

        self._workers: dict[int, _Worker] = {}  # pid -> worker
        self._draining: dict[int, float] = {}  # pid -> SIGKILL deadline
        # The one recycle in progress. The old worker stays in _workers and
        # serves until its replacement does.
        self._replacement: _Replacement | None = None
        self._shutdown_requested = False
        self._shutdown_signaled = False
        self._force_kill = False
        # Set when a worker exits with an error and is not replaced.
        self._unreplaced_failure = False
        # Set when a worker did not start and ``respawn_failed`` is on.
        self._boot_failure = False
        # Interruptible sleep: request_shutdown() wakes the loop immediately
        # instead of waiting out the current check interval.
        self._wakeup = threading.Event()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Fork the initial set of workers, one per slot."""
        for slot in range(self.processes):
            self._spawn_slot(slot)

    def run(self) -> int:
        """Supervise until all workers have exited.

        Without ``respawn_failed`` the loop also ends when every worker has
        died on its own (matching the historical runbolt behavior of the
        parent exiting once all children are gone).

        Returns:
            The exit status for the parent: 1 when the workers ended without a
            shutdown request and at least one of them exited with an error,
            and 1 when ``respawn_failed`` is on and a worker did not start,
            else 0. A process manager then sees the failure, for example
            ``Restart=on-failure`` in systemd.
        """
        try:
            self.start()
            self._supervise()
        except Exception:
            # A spawn can fail, for example when a pool of the parent does not
            # close before the fork. The workers that run must not stay on the
            # port with no supervisor, so they stop before the error goes up.
            self._log("The supervisor failed; stopping its workers")
            self._shutdown_requested = True
            self._supervise()
            raise
        if self._boot_failure:
            return 1
        if self._unreplaced_failure and not self._shutdown_requested:
            self._log("Every worker has exited and at least one failed; stopping with exit status 1")
            return 1
        return 0

    def _supervise(self) -> None:
        while self._workers or self._draining:
            self._wakeup.wait(self._next_wait())
            self._wakeup.clear()
            self.tick()

    def _next_wait(self) -> float:
        """The check interval, cut short to wake at a replacement's deadline."""
        replacement = self._replacement
        if replacement is None or replacement.candidate is None:
            return self.check_interval
        until_deadline = replacement.deadline - self._clock()
        return min(self.check_interval, max(until_deadline, 0.0))

    def tick(self) -> None:
        """One supervision pass: reap, then recycle/terminate as needed."""
        self._reap()
        # Readiness is observed once per pass, before the clock is read: a
        # decision then rests on what was seen by ``now``, never on a later read.
        serving = self._read_readiness()
        now = self._clock()
        if self._shutdown_requested:
            self._begin_shutdown()
        else:
            self._advance_replacement(now, serving)
            self._check_limits(now)
        self._enforce_deadlines(now)

    def request_shutdown(self) -> None:
        """Begin graceful shutdown; a second call escalates to SIGKILL."""
        if self._shutdown_requested:
            self._force_kill = True
        self._shutdown_requested = True
        self._wakeup.set()

    def active_worker_count(self) -> int:
        return len(self._workers)

    def has_draining_workers(self) -> bool:
        return bool(self._draining)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _read_readiness(self) -> frozenset[int]:
        """Read once whether each worker serves: the pids seen serving.

        Every worker is read, so that what it signals is consumed whether or
        not a replacement waits for it."""
        if self._is_ready is None:
            return frozenset()
        return frozenset(pid for pid in list(self._workers) if self._is_ready(pid))

    def _spawn_slot(self, slot: int) -> int:
        pid = self._spawn(slot)
        self._workers[pid] = _Worker(slot=slot, pid=pid, started_at=self._clock())
        return pid

    def _reap(self) -> None:
        """Collect exited children without blocking."""
        while True:
            try:
                pid, status = self._waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            except OSError as exc:
                if exc.errno == errno.ECHILD:
                    return
                raise
            if pid == 0:
                return
            self._on_worker_exit(pid, status)

    def _on_worker_exit(self, pid: int, status: int) -> None:
        # Whatever it was, its readiness state goes with it: a new process
        # that gets the same pid starts with none.
        if self._forget is not None:
            self._forget(pid)
        if pid in self._draining:
            del self._draining[pid]
            return

        worker = self._workers.pop(pid, None)
        if worker is None:
            return

        replacement = self._replacement
        if replacement is not None and not self._shutdown_requested:
            if pid == replacement.candidate:
                code = os.waitstatus_to_exitcode(status)
                self._replacement_failed(f"exited before it served (code {code})")
                return
            if pid == replacement.incumbent:
                # The old worker is gone first: its replacement, if one boots,
                # takes the slot as it is; else the slot is served again below.
                self._replacement = None
                if replacement.candidate is not None:
                    return

        if self._shutdown_requested:
            return

        exit_code = os.waitstatus_to_exitcode(status)
        if self.respawn_failed and exit_code == WORKER_BOOT_ERROR:
            # The worker did not listen on the port. A replacement fails the
            # same way, so the supervisor stops the other workers and reports it.
            self._boot_failure = True
            self._shutdown_requested = True
            self._log(
                f"Worker {pid} (slot {worker.slot}) failed to start (code {exit_code}). "
                f"A new worker fails the same way; stopping with exit status 1"
            )
        elif self.respawn_failed:
            self._log(f"Worker {pid} (slot {worker.slot}) exited unexpectedly (code {exit_code}); respawning")
            self._spawn_slot(worker.slot)
        else:
            if exit_code != 0:
                self._unreplaced_failure = True
            if self._release_slot is not None:
                self._release_slot(worker.slot)
            self._log(
                f"Worker {pid} (slot {worker.slot}) exited unexpectedly (code {exit_code}); "
                f"not respawning (enable with --respawn-failed-workers)"
            )

    def _check_limits(self, now: float) -> None:
        if self._replacement is not None:
            # One replacement at a time: capacity never drops by more than one
            # worker, and a slow boot does not pile up forks.
            return
        for worker in list(self._workers.values()):
            if now < worker.recycle_after:
                continue
            reason = self._limit_violation(worker, now)
            if reason is not None:
                self._recycle(worker, reason)
                # At most one recycle per tick: staggers respawns when every
                # worker crosses a limit at once (common with a shared leak),
                # so capacity never drops to all-cold workers simultaneously.
                return

    def _limit_violation(self, worker: _Worker, now: float) -> str | None:
        if self.lifetime_seconds is not None and now - worker.started_at >= self.lifetime_seconds:
            return f"lifetime {self.lifetime_seconds:.0f}s reached"
        if self.max_rss_bytes is not None:
            rss = self._rss_reader(worker.pid)
            if rss is not None and rss > self.max_rss_bytes:
                return f"rss {rss / MIB:.0f}MiB exceeds limit {self.max_rss_bytes / MIB:.0f}MiB"
        return None

    def _recycle(self, worker: _Worker, reason: str) -> None:
        self._log(f"Recycling worker {worker.pid} (slot {worker.slot}): {reason}")
        if self._is_ready is None:
            # No way to know when a replacement serves: spawn it, then stop
            # the old worker (SO_REUSEPORT allows the overlap).
            self._spawn_slot(worker.slot)
            del self._workers[worker.pid]
            self._terminate(worker.pid)
            return
        self._replacement = _Replacement(incumbent=worker.pid, slot=worker.slot, reason=reason)
        self._spawn_candidate(self._replacement)

    def _spawn_candidate(self, replacement: _Replacement) -> None:
        replacement.attempt += 1
        replacement.candidate = self._spawn_slot(replacement.slot)
        replacement.deadline = self._clock() + self.ready_timeout

    def _advance_replacement(self, now: float, serving: frozenset[int]) -> None:
        """Stop the old worker once its replacement serves; stop a replacement
        that is late; boot the next one when its pause is over."""
        replacement = self._replacement
        if replacement is None:
            return
        candidate = replacement.candidate
        if candidate is None:
            if now >= replacement.retry_at:
                self._spawn_candidate(replacement)
            return
        # A replacement counts as serving only if it was seen serving by its
        # deadline: ``serving`` was read before ``now``, so a byte that comes
        # after this pass's read waits for the next pass and its later clock.
        if now <= replacement.deadline and candidate in serving:
            self._replacement = None
            if replacement.incumbent in self._workers:
                del self._workers[replacement.incumbent]
                self._terminate(replacement.incumbent)
            return
        if now >= replacement.deadline:
            # The late replacement stops; the old worker keeps serving.
            del self._workers[candidate]
            self._terminate(candidate)
            self._replacement_failed(f"did not serve within {self.ready_timeout:.0f}s")

    def _replacement_failed(self, why: str) -> None:
        replacement = self._replacement
        assert replacement is not None
        self._log(
            f"Replacement {replacement.candidate} of worker {replacement.incumbent} "
            f"(slot {replacement.slot}) {why}; worker {replacement.incumbent} keeps serving"
        )
        replacement.candidate = None
        now = self._clock()
        if replacement.attempt < REPLACEMENT_ATTEMPTS:
            replacement.retry_at = now + REPLACEMENT_RETRY_DELAY * 2 ** (replacement.attempt - 1)
            return
        self._replacement = None
        incumbent = self._workers.get(replacement.incumbent)
        if incumbent is not None:
            incumbent.recycle_after = now + self.ready_timeout
        self._log(
            f"{REPLACEMENT_ATTEMPTS} replacements of worker {replacement.incumbent} failed; "
            f"the next is tried in {self.ready_timeout:.0f}s"
        )

    def _terminate(self, pid: int) -> None:
        self._draining[pid] = self._clock() + self.kill_timeout
        # ProcessLookupError: already dead; the next reap pass clears it.
        with contextlib.suppress(ProcessLookupError):
            self._kill(pid, signal.SIGTERM)

    def _begin_shutdown(self) -> None:
        if not self._shutdown_signaled:
            self._shutdown_signaled = True
            worker_count = len(self._workers)
            if worker_count:
                self._log(f"Shutting down {worker_count} worker{'s' if worker_count != 1 else ''}...")
            for pid in list(self._workers):
                del self._workers[pid]
                self._terminate(pid)
            self._replacement = None
            # A slot keeps its socket for a replacement. No replacement comes
            # now, so close it: a new connection is refused while the workers
            # drain, and does not wait in a queue that no worker reads.
            if self._release_slot is not None:
                for slot in range(self.processes):
                    self._release_slot(slot)
        if self._force_kill:
            for pid in self._draining:
                self._draining[pid] = 0.0

    def _enforce_deadlines(self, now: float) -> None:
        for pid, deadline in list(self._draining.items()):
            if now >= deadline:
                self._log(f"Worker {pid} did not exit within kill timeout; sending SIGKILL")
                with contextlib.suppress(ProcessLookupError):
                    self._kill(pid, signal.SIGKILL)
                # Push the deadline out so a slow reap doesn't re-SIGKILL.
                self._draining[pid] = now + self.kill_timeout
