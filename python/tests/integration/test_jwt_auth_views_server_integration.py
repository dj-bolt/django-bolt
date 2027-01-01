"""JWTAuthViews over a real server with two worker processes and one shared store.

On macOS each process listens on a separate port. On Linux both workers
share a port and the kernel selects a worker for each new connection.
"""

from __future__ import annotations

import sys

import pytest

from .apps import app_module

pytestmark = pytest.mark.server_integration

LOGIN = {"username": "user", "password": "correct"}
NEW_CONNECTION = {"Connection": "close", "Sec-Fetch-Site": "same-origin"}


def _post(server, path, refresh=None, **kwargs):
    """Send a POST on a new connection with one refresh token, or no cookie."""
    server.client.cookies.clear()
    headers = dict(NEW_CONNECTION)
    if refresh is not None:
        headers["Cookie"] = f"refresh_token={refresh}"
    return server.request("POST", path, headers=headers, **kwargs)


def _login(server):
    response = _post(server, "/auth/login", json=LOGIN)
    assert response.status_code == 200, response.text
    return response.cookies["refresh_token"]


def _refresh(server, token):
    response = _post(server, "/auth/refresh", token)
    assert response.status_code == 200, response.text
    return response.cookies["refresh_token"]


def _check_session_lifecycle(project):
    if sys.platform == "darwin":
        # Both servers use the same project and store. macOS can send every request on a shared port to one process.
        with project.start() as first, project.start() as second:
            assert first.get("/pid").json()["pid"] != second.get("/pid").json()["pid"]
            _exercise_session(first, second)
    else:
        with project.start(processes=2) as server:
            server.wait_for_workers(2)
            _exercise_session(server, server)


def _exercise_session(issuer, peer):
    # A used refresh token that comes back ends its family, also the token that replaced it.
    first = _login(issuer)
    second = _refresh(peer, first)
    assert _post(issuer, "/auth/refresh", first).status_code == 401
    assert _post(peer, "/auth/refresh", second).status_code == 401

    # Logout ends the session.
    logged_out = _login(issuer)
    assert _post(peer, "/auth/logout", logged_out).status_code == 200
    assert _post(issuer, "/auth/refresh", logged_out).status_code == 401

    # Logout-all ends each older session. A new login works.
    old = _login(issuer)
    assert _post(peer, "/auth/logout-all", old).status_code == 200
    assert _post(issuer, "/auth/refresh", old).status_code == 401
    _refresh(peer, _login(issuer))


@pytest.mark.redis
def test_session_lifecycle_on_a_shared_redis_store(make_server_project, redis_cache_settings):
    project = make_server_project(api_module=app_module("jwt_auth_views"), settings_extra=redis_cache_settings)

    _check_session_lifecycle(project)


def test_session_lifecycle_on_the_database_store(make_server_project):
    project = make_server_project(
        api_module=app_module("jwt_auth_views"),
        installed_apps=["django_bolt.auth.revocation_db"],
        settings_extra='REVOCATION_STORE = "database"\n',
    )
    project.manage("migrate")

    _check_session_lifecycle(project)
