"""SPIKE: ``request.stream()`` in process and on a real socket."""

from __future__ import annotations

import hashlib
import json
import socket
import time

import pytest

from django_bolt.testing import TestClient

from .integration.apps import app_module
from .integration.apps.body_stream import api
from .integration.conftest import make_server_project  # noqa: F401

BODY = bytes(range(256)) * 1024


def _plan(path: str) -> dict:
    handler_id = next(hid for method, route, hid, _ in api._routes if route == path and method == "POST")
    return api._handler_middleware[handler_id]


@pytest.mark.parametrize(
    ("path", "streams"),
    [("/stream", True), ("/early", True), ("/typed", False), ("/body-and-stream", False), ("/sync", False)],
)
def test_only_an_async_handler_with_no_other_body_reader_streams(path, streams):
    assert _plan(path)["streams_body"] is streams
    assert _plan(path)["needs_body"] is not streams


def test_a_route_that_does_not_call_stream_has_no_plan_entry():
    assert "streams_body" not in _plan("/json")


def test_the_test_client_streams_the_body():
    with TestClient(api) as client:
        result = client.post("/stream", content=BODY).json()
        empty = client.post("/stream").json()
    assert (result["size"], result["sha256"]) == (len(BODY), hashlib.sha256(BODY).hexdigest())
    assert (empty["size"], empty["chunks"]) == (0, 0)


def test_a_route_with_the_body_in_memory_gives_one_chunk():
    item = json.dumps({"name": "x"}).encode()
    with TestClient(api) as client:
        assert client.post("/typed", content=item).json() == {"name": "x", "chunks": 1, "size": len(item)}
        assert client.post("/body-and-stream", content=b"abc").json() == {"body": 3, "chunks": 1}
        assert client.post("/sync", content=b"abc").json() == {"sizes": [3]}


@pytest.mark.server_integration
def test_real_socket(make_server_project):  # noqa: F811
    project = make_server_project(
        api_module=app_module("body_stream"), settings_extra="BOLT_MAX_UPLOAD_SIZE = 1_000_000"
    )
    with project.start() as server:

        def chunks(total: int):
            for _ in range(total // 10_000):
                yield b"x" * 10_000

        result = server.request("POST", "/stream", content=chunks(500_000)).json()
        assert (result["size"], result["sha256"]) == (500_000, hashlib.sha256(b"x" * 500_000).hexdigest())

        # Declared length: refused before the handler. Chunked: in the stream.
        assert server.request("POST", "/stream", content=b"x" * 1_000_001).status_code == 413
        assert len(server.request("GET", "/log").json()["log"]) == 1
        assert server.request("POST", "/stream", content=chunks(2_000_000)).status_code == 413
        assert server.request("GET", "/log").json()["log"][-1]["outcome"].startswith("RequestBodyTooLarge")

        # The client goes away: the handler gets an exception, not a short body.
        with socket.create_connection((server.host, server.port)) as sock:
            sock.sendall(b"POST /stream HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\nabc")
            time.sleep(0.3)
        deadline = time.monotonic() + 5
        while (last := server.request("GET", "/log").json()["log"][-1])["outcome"] == "running":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert last["outcome"].startswith("ClientDisconnect")
        assert last["size"] == 3
