"""The Rust access log has a line for a response that Rust gives before the handler."""

from __future__ import annotations

import re
import time

import pytest

from .apps import app_module
from .helpers import access_log_settings


@pytest.mark.server_integration
def test_access_log_writes_one_429_line_for_each_second_of_a_flood(make_server_project):
    project = make_server_project(
        api_module=app_module("access_log_rejections"),
        settings_extra=access_log_settings(),
    )
    with project.start(startup_path="/health") as server:
        # The route takes one request for each second. The server has one worker.
        statuses = [server.request("GET", "/limited").status_code for _ in range(40)]
        time.sleep(1.2)
        statuses += [server.request("GET", "/limited").status_code for _ in range(2)]
    rejected = statuses.count(429)
    assert rejected >= 38
    assert statuses[-1] == 429

    lines = [line for line in project.path("access.log").read_text().splitlines() if " 429 " in line]
    matches = [re.fullmatch(r"WARNING GET /limited 429 \S+ms(?: \| suppressed: (\d+))?", line) for line in lines]
    assert all(matches), lines
    # One line for each second: the flood can cross one second, and the last 429 is in a later second.
    assert 2 <= len(lines) <= 3, lines
    # Each 429 with no line is in the count of a later line.
    assert len(lines) + sum(int(match.group(1) or 0) for match in matches) == rejected


@pytest.mark.server_integration
def test_access_log_has_a_line_for_each_response_of_a_route(make_server_project):
    project = make_server_project(
        api_module=app_module("access_log_rejections"),
        settings_extra=access_log_settings(),
    )
    with project.start(startup_path="/health") as server:
        assert server.request("GET", "/open").status_code == 200
        assert server.request("GET", "/private").status_code == 401
        assert server.request("GET", "/private", headers={"x-api-key": "secret"}).status_code == 200
        assert server.request("GET", "/limited").status_code == 200
        assert server.request("GET", "/limited").status_code == 429
        assert server.request("GET", "/items/abc").status_code == 422
        assert server.request("GET", "/open/", follow_redirects=False).status_code == 308
        assert server.request("OPTIONS", "/open").status_code == 204
        # The path has a route, but not for this method.
        assert server.request("POST", "/open").status_code == 405
        assert server.request("GET", "/no-route").status_code == 404
    lines = [line.rsplit(" ", 1)[0] for line in project.path("access.log").read_text().splitlines()]

    assert [line for line in lines if "/health" not in line] == [
        "INFO GET /open 200",
        "WARNING GET /private 401",
        "INFO GET /private 200",
        "INFO GET /limited 200",
        "WARNING GET /limited 429",
        "WARNING GET /items/abc 422",
        "INFO GET /open/ 308",
        "INFO OPTIONS /open 204",
        "WARNING POST /open 405",
        "WARNING GET /no-route 404",
    ]


@pytest.mark.server_integration
def test_access_log_has_a_line_for_a_request_that_the_entry_checks_refuse(make_server_project):
    """The entry middleware answers before the handler of the access log runs."""
    project = make_server_project(
        api_module=app_module("access_log_rejections"),
        settings_extra=access_log_settings() + "\nBOLT_MAX_HEADER_SIZE = 100\n",
    )
    with project.start(startup_path="/health") as server:
        assert server.request("GET", "/open", headers={"host": "a.example, b.example"}).status_code == 400
        assert server.request("GET", "/no-route", headers={"x-big": "a" * 101}).status_code == 431
    lines = [line.rsplit(" ", 1)[0] for line in project.path("access.log").read_text().splitlines()]

    assert [line for line in lines if "/health" not in line] == [
        "WARNING GET /open 400",
        "WARNING GET /no-route 431",
    ]
