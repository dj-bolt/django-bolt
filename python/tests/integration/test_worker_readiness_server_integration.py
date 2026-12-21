"""The readiness pipes of a real runbolt: none outlives its use, none is shared.

Each forked worker gets a pipe to tell the supervisor it serves. A fork copies
every read end the supervisor holds, and the supervisor holds one for each
worker that has not been read serving: a worker must close the copies, and the
supervisor must read and close every pipe, the initial workers' too.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from .apps import app_module
from .helpers import child_pids

pytestmark = [
    pytest.mark.server_integration,
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Reads /proc."),
]

PROCESSES = 4


def _pipes(pid: int) -> set[str]:
    """The pipes a process holds open, past its standard streams."""
    pipes = set()
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        if int(fd.name) <= 2:
            continue
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.startswith("pipe:"):
            pipes.add(target)
    return pipes


def test_workers_share_no_readiness_pipe_and_the_supervisor_keeps_none(make_server_project):
    project = make_server_project(api_module=app_module("hello"))
    with project.start(processes=PROCESSES) as server:
        supervisor = server.process.pid
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            workers = child_pids(supervisor)
            if len(workers) == PROCESSES and not _pipes(supervisor):
                break
            time.sleep(0.2)
        workers = child_pids(supervisor)
        assert len(workers) == PROCESSES
        # Every worker was read serving: no read end is left in the supervisor.
        assert _pipes(supervisor) == set()
        # A worker's pipes are its own (its write end, the runtime's): none is
        # a copy of a pipe another process holds.
        held = {pid: _pipes(pid) for pid in workers}
        for pid, pipes in held.items():
            others = set().union(*(p for other, p in held.items() if other != pid))
            assert not pipes & others, f"worker {pid} shares {pipes & others}"
