"""A recycled worker loses no request: each write lands once, on the first try.

A proxy in front (nginx, a load balancer) opens a connection for each request
and does not retry a POST. So the client here sends each write once, on a new
connection, and counts every reset or non-200 as a lost write. Each write
carries an id that the app records, so the test also sees a write that ran
without an answer, or ran twice.
"""

from __future__ import annotations

import collections
import itertools
import sys
import threading
import time

import httpx
import pytest

from .apps import app_module
from .helpers import child_pids

pytestmark = [
    pytest.mark.server_integration,
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Multiprocess only runs on Linux."),
]

DURATION_S = 12.0
CONCURRENCY = 16


def _write_without_retry(url: str, on_tick) -> tuple[set[str], set[str], collections.Counter[str]]:
    deadline = time.monotonic() + DURATION_S
    ids = itertools.count()
    lock = threading.Lock()
    sent: set[str] = set()
    answered: set[str] = set()
    errors: collections.Counter[str] = collections.Counter()

    def one_client() -> None:
        while time.monotonic() < deadline:
            with lock:
                write_id = f"w{next(ids)}"
                sent.add(write_id)
            try:
                response = httpx.post(f"{url}/{write_id}", headers={"Connection": "close"}, timeout=15)
                outcome = None if response.status_code == 200 else f"status={response.status_code}"
            except httpx.HTTPError as exc:
                outcome = type(exc).__name__
            with lock:
                if outcome is None:
                    answered.add(write_id)
                else:
                    errors[outcome] += 1

    threads = [threading.Thread(target=one_client) for _ in range(CONCURRENCY)]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        on_tick()
        time.sleep(0.2)
    return sent, answered, errors


def test_recycled_workers_lose_no_write(make_server_project, tmp_path):
    write_log = tmp_path / "writes.log"
    project = make_server_project(api_module=app_module("recycle_writes"))
    server = project.start(
        processes=2,
        extra_args=["--workers", "1", "--workers-lifetime", "2", "--workers-kill-timeout", "5"],
        env={"WRITE_LOG": str(write_log)},
    )
    workers: set[int] = set()
    try:
        sent, answered, errors = _write_without_retry(
            server.url("/write"), on_tick=lambda: workers.update(child_pids(server.process.pid))
        )
    finally:
        stdout, stderr = server.stop()

    recorded = collections.Counter(line.split()[0] for line in write_log.read_text().splitlines())
    assert len(workers) - 2 >= 4, f"expected several recycles under load, saw {workers}"
    assert len(answered) > 200, f"the load barely ran: {len(answered)}"
    assert not errors, f"writes were lost while workers were recycled: {dict(errors)} of {len(sent)}"
    assert answered == sent
    assert [write_id for write_id, times in recorded.items() if times > 1] == []
    assert set(recorded) == sent
    assert server.process.returncode == 0, f"stdout:\n{stdout}\nstderr:\n{stderr}"
