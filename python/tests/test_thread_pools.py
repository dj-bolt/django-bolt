from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection

from tests.thread_pools import shutdown_closing_connections


@pytest.mark.django_db(transaction=True)
def test_shutdown_closes_each_connection_when_the_pool_starts_fewer_threads_than_its_limit():
    both_open = threading.Barrier(2, timeout=5)

    def open_connection():
        connection.ensure_connection()
        both_open.wait()
        return connection.connection

    pool = ThreadPoolExecutor(max_workers=3)
    try:
        futures = [pool.submit(open_connection) for _ in range(2)]
        first, second = (future.result() for future in futures)
        assert first is not second
        # Reproduce the extra idle permit seen on free-threaded CPython.
        # The executor can then queue all three cleanup calls on the two existing threads.
        for _ in range(2):
            assert pool._idle_semaphore.acquire(timeout=5)
        pool._idle_semaphore.release(3)
    finally:
        shutdown_closing_connections(pool)

    for database in (first, second):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            database.cursor()
