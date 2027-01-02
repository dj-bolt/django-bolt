from __future__ import annotations

import json
import socket

import pytest

from .apps import app_module
from .helpers import ServerProject, SimpleWebSocketClient

pytestmark = pytest.mark.server_integration


def _make_project(make_server_project) -> ServerProject:
    return make_server_project(api_module=app_module("ws_asgi_mount"))


def test_mounted_asgi_app_serves_websocket(make_server_project):
    project = _make_project(make_server_project)

    with (
        project.start() as server,
        SimpleWebSocketClient(server.host, server.port, "/mounted/ws") as websocket,
    ):
        websocket.receive_text()
        websocket.send_text("hello")
        assert websocket.receive_text() == "echo:hello"
        websocket.send_text("bye")
        code, reason = websocket.receive_close()

    assert code == 1000
    assert reason == "done"


def test_mounted_asgi_websocket_scope_follows_spec(make_server_project):
    project = _make_project(make_server_project)

    with (
        project.start() as server,
        SimpleWebSocketClient(
            server.host,
            server.port,
            "/mounted/ws?token=abc",
            headers={"Authorization": "Bearer secret-token"},
        ) as websocket,
    ):
        scope = json.loads(websocket.receive_text())

    # ASGI keeps the mount prefix on the path. A router strips root_path itself.
    assert scope["path"] == "/mounted/ws"
    assert scope["root_path"] == "/mounted"
    assert scope["query_string"] == "token=abc"
    assert scope["authorization"] == "Bearer secret-token"


def test_mounted_asgi_websocket_scope_decodes_path_and_keeps_utf8_headers(make_server_project):
    project = _make_project(make_server_project)

    with (
        project.start() as server,
        SimpleWebSocketClient(
            server.host,
            server.port,
            "/mounted/caf%C3%A9/",
            headers={"X-Name": "café"},
        ) as websocket,
    ):
        scope = json.loads(websocket.receive_text())

    # ASGI decodes path. raw_path keeps the bytes from the request line.
    assert scope["path"] == "/mounted/café/"
    assert scope["raw_path"] == "/mounted/caf%C3%A9/"
    assert scope["x_name"] == "café"


@pytest.mark.parametrize(
    ("settings_extra", "scheme"),
    [
        # A client that is not a declared proxy cannot choose the scheme.
        ("", "ws"),
        # A declared proxy can. The test client connects from loopback.
        ('BOLT_TRUSTED_PROXIES = ["127.0.0.0/8"]', "wss"),
    ],
)
def test_mounted_asgi_websocket_scheme_follows_x_forwarded_proto_only_from_a_trusted_proxy(
    make_server_project, settings_extra, scheme
):
    project = make_server_project(api_module=app_module("ws_asgi_mount"), settings_extra=settings_extra)

    with (
        project.start() as server,
        SimpleWebSocketClient(
            server.host,
            server.port,
            "/mounted/ws",
            headers={"X-Forwarded-Proto": "https"},
        ) as websocket,
    ):
        assert json.loads(websocket.receive_text())["scheme"] == scheme


def test_registered_route_still_wins_over_mounts(make_server_project):
    project = _make_project(make_server_project)

    with (
        project.start() as server,
        SimpleWebSocketClient(server.host, server.port, "/ws/direct") as websocket,
    ):
        assert websocket.receive_text() == "route"


def test_django_mount_does_not_take_websocket_connections(make_server_project):
    """Django serves HTTP only, so the server refuses the handshake with 404 and no 101."""
    project = _make_project(make_server_project)

    with project.start() as server, socket.create_connection((server.host, server.port), timeout=5) as sock:
        sock.sendall(
            b"GET /django/ws HTTP/1.1\r\nHost: %s\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n" % server.host.encode()
        )
        chunks = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)

    head = b"".join(chunks).partition(b"\r\n\r\n")[0].lower()
    assert head.startswith(b"http/1.1 404 not found"), head
    assert b"connection: close" in head


def test_pending_receives_get_the_same_disconnect_code(make_server_project):
    with _make_project(make_server_project).start() as server:
        with SimpleWebSocketClient(server.host, server.port, "/mounted/disconnect") as websocket:
            websocket._send_frame(8, (4000).to_bytes(2, "big"))
            assert websocket.receive_close() == (4000, "")
        assert server.wait_for_json("/closes", lambda body: len(body["codes"]) == 2) == {"codes": [4000, 4000]}
