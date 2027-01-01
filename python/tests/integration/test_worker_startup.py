"""Verify startup of real workers with separate SO_REUSEPORT listeners."""

from __future__ import annotations

import sys

import pytest

from .apps import app_module

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux balances SO_REUSEPORT connections.")


@pytest.mark.server_integration
def test_worker_waits_for_siblings_before_accepting_connections(make_server_project):
    """A client can create its whole pool of persistent connections after the first response."""
    project = make_server_project(api_module=app_module("worker_startup"))

    with project.start(processes=2) as server:
        assert server.get("/pid").json()["both_started"]
        server.wait_for_workers(2)


@pytest.mark.server_integration
def test_stalled_sibling_does_not_block_startup(make_server_project):
    project = make_server_project(api_module=app_module("worker_startup"))

    with project.start(processes=2, env={"HOLD_SECOND": "1"}) as server:
        assert not server.get("/pid").json()["both_started"]
        project.path("release").touch()
        server.wait_for_workers(2)
