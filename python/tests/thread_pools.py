"""Shut down a test thread pool without leaking its database connections."""

from __future__ import annotations

import concurrent.futures
import threading

from django.db import connections


def shutdown_closing_connections(pool: concurrent.futures.ThreadPoolExecutor) -> None:
    """Close the Django connections of each pool thread, then shut the pool down.

    A pool thread keeps its connection in thread-local storage. A thread that
    exits with the connection open leaves it to the garbage collector, which
    reports a ResourceWarning under a later, unrelated test.

    Only the existing threads can hold connections. The executor can start
    fewer threads than its limit even when all cleanup tasks are queued.
    """
    pending = set(pool._threads)
    arrived = threading.Condition()

    def close_on_this_thread() -> None:
        with arrived:
            if not pending:
                return
            # Keep each worker here until every original worker has a cleanup task.
            pending.discard(threading.current_thread())
            if not pending:
                arrived.notify_all()
            ready = arrived.wait_for(lambda: not pending, timeout=5)
        connections.close_all()
        if not ready:
            raise TimeoutError("Not all database workers reached cleanup")

    try:
        # New workers can take tasks too. Queue enough for the whole pool.
        workers = pool._max_workers if pending else 0
        for future in [pool.submit(close_on_this_thread) for _ in range(workers)]:
            future.result()
    finally:
        # A close error still shows, and the pool threads still stop.
        pool.shutdown(wait=True)
