"""BoltAPI(error_formatter=...) over a real ``runbolt`` server.

runbolt gives the formatter to the Rust server at startup, so the errors of
the Rust core use it too.
"""

from __future__ import annotations

import pytest

from .apps import app_module
from .helpers import access_log_settings


@pytest.mark.server_integration
def test_problem_details_end_to_end(make_server_project):
    project = make_server_project(api_module=app_module("error_formatter"))
    with project.start(startup_path="/health") as server:
        unauthenticated = server.request("GET", "/private")
        missing = server.request("GET", "/nowhere")
        invalid = server.request("GET", "/items/not-a-uuid")
        conflict = server.request("GET", "/conflict")
        ok = server.request("GET", "/health")

    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["content-type"] == "application/problem+json"
    assert unauthenticated.headers["www-authenticate"] == "Bearer"
    assert unauthenticated.json() == {
        "type": "about:blank",
        "title": "Unauthorized",
        "status": 401,
        "detail": "Authentication required",
        "instance": "/private",
    }

    assert missing.status_code == 404
    assert missing.json()["instance"] == "/nowhere"

    assert invalid.status_code == 422
    assert invalid.json()["errors"][0]["loc"] == ["path", "item_id"]

    assert conflict.status_code == 409
    assert conflict.headers["content-type"] == "application/problem+json"
    assert conflict.json()["detail"] == "Already exists"

    assert ok.json() == {"status": "ok"}


@pytest.mark.server_integration
def test_problem_details_with_a_lifespan(make_server_project):
    """runbolt starts an app with a lifespan in a separate branch. That branch also gives the formatter."""
    project = make_server_project(api_module=app_module("error_formatter_lifespan"))
    with project.start(startup_path="/health") as server:
        missing = server.request("GET", "/nowhere")
        conflict = server.request("GET", "/conflict")

    assert missing.status_code == 404
    assert missing.headers["content-type"] == "application/problem+json"
    assert missing.json()["instance"] == "/nowhere"
    assert conflict.status_code == 409
    assert conflict.headers["content-type"] == "application/problem+json"


@pytest.mark.server_integration
def test_async_formatter_that_suspends_end_to_end(make_server_project):
    """The server reads the kind of the formatter at startup. Each error then waits for the formatter."""
    project = make_server_project(api_module=app_module("error_formatter_async"))
    with project.start(startup_path="/health") as server:
        answers = {
            path: server.request("GET", path) for path in ("/private", "/nowhere", "/conflict", "/conflict-async")
        }
        ok = server.request("GET", "/health")

    kinds = {"/private": (401, "not_authenticated"), "/nowhere": (404, "not_found")}
    for path, answer in answers.items():
        status, kind = kinds.get(path, (409, "conflict"))
        assert answer.status_code == status, answer.text
        assert answer.json() == {"kind": kind, "path": path}
    assert answers["/private"].headers["www-authenticate"] == "Bearer"
    assert ok.json() == {"status": "ok"}


@pytest.mark.server_integration
def test_async_formatter_that_suspends_formats_a_request_that_the_entry_checks_refuse(make_server_project):
    """The entry middleware waits for the formatter. Then it writes the access-log line."""
    project = make_server_project(
        api_module=app_module("error_formatter_async"),
        settings_extra=access_log_settings() + "\nBOLT_MAX_HEADER_SIZE = 100\n",
    )
    with project.start(startup_path="/health") as server:
        invalid_host = server.request("GET", "/private", headers={"host": "a.example, b.example"})
        too_large = server.request("GET", "/nowhere", headers={"x-big": "a" * 101})
        ok = server.request("GET", "/health")
    lines = [line.rsplit(" ", 1)[0] for line in project.path("access.log").read_text().splitlines()]

    assert invalid_host.status_code == 400, invalid_host.text
    assert invalid_host.json() == {"kind": "invalid_host", "path": "/private"}
    assert too_large.status_code == 431, too_large.text
    assert too_large.json() == {"kind": "header_too_large", "path": "/nowhere"}
    assert ok.json() == {"status": "ok"}
    assert [line for line in lines if "/health" not in line] == [
        "WARNING GET /private 400",
        "WARNING GET /nowhere 431",
    ]


@pytest.mark.server_integration
def test_async_formatter_that_suspends_on_a_request_lane(make_server_project):
    """A lane has no event loop. It waits while a worker loop of the server runs the formatter."""
    project = make_server_project(api_module=app_module("error_formatter_async_lane"))
    with project.start(startup_path="/health") as server:
        answers = {path: server.request("GET", path) for path in ("/conflict", "/private", "/nowhere")}
        again = server.request("GET", "/conflict")
        ok = server.request("GET", "/health")

    statuses = {"/conflict": (409, "conflict"), "/private": (401, "not_authenticated"), "/nowhere": (404, "not_found")}
    for path, answer in {**answers, "/conflict ": again}.items():
        status, kind = statuses[path.strip()]
        assert answer.status_code == status, answer.text
        assert answer.json() == {"kind": kind, "path": path.strip()}
        # The middleware got the formatted response, on the thread of the request.
        assert answer.headers["x-status-seen"] == str(status)
        assert answer.headers["x-tenant"] == "acme"
    assert ok.json() == {"status": "ok"}
