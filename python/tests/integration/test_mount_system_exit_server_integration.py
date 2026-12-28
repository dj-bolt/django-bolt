from __future__ import annotations

import pytest

from .apps import app_module

pytestmark = pytest.mark.server_integration


def test_mounts_serve_requests_after_a_mounted_app_calls_sys_exit(make_server_project):
    """runbolt runs its own copy of the loop thread, with uvloop when it is installed."""
    project = make_server_project(
        api_module=app_module("mount_system_exit"), settings_extra="BOLT_ASGI_MOUNT_TIMEOUT = 2"
    )

    with project.start() as server:
        exited = server.get("/exits")
        works = server.get("/works")

    assert exited.status_code == 500
    assert works.status_code == 200
    assert works.text == "ok"
