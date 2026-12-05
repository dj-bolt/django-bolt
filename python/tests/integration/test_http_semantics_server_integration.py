"""A real server answers requests that TestClient cannot send.

TestClient skips the parser of actix-http. These tests send raw bytes to runbolt.
"""

from __future__ import annotations

import socket
import time

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient

pytestmark = pytest.mark.server_integration


def _send(server, raw: bytes) -> bytes:
    """Send the raw request on a new connection and return the reply up to EOF."""
    with socket.create_connection((server.host, server.port), timeout=5) as sock:
        sock.sendall(raw)
        chunks = []
        while chunk := sock.recv(65536):
            chunks.append(chunk)
    return b"".join(chunks)


def _http11(server, method: bytes, target: bytes, extra: bytes = b"") -> bytes:
    host = server.host.encode()
    return _send(server, b"%s %s HTTP/1.1\r\nHost: %s\r\n%sConnection: close\r\n\r\n" % (method, target, host, extra))


def _split(reply: bytes) -> tuple[bytes, dict[bytes, bytes], bytes]:
    """Return the status line, the headers with lowercase names, and the body."""
    head, _, body = reply.partition(b"\r\n\r\n")
    status, *lines = head.split(b"\r\n")
    headers = {}
    for line in lines:
        name, _, value = line.partition(b":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


# The connection timeouts. The tests set 1 s, so no test waits for the defaults of 5 s and 75 s.
_SHORT_TIMEOUTS = {"DJANGO_BOLT_CLIENT_REQUEST_TIMEOUT": "1", "DJANGO_BOLT_KEEP_ALIVE": "1"}


def _read_until_eof(sock: socket.socket) -> tuple[bytes, float]:
    """Read up to EOF. Return the bytes and the seconds until EOF."""
    start = time.monotonic()
    chunks = []
    while chunk := sock.recv(65536):
        chunks.append(chunk)
    return b"".join(chunks), time.monotonic() - start


def _recv(sock: socket.socket, so_far: bytes) -> bytes:
    """Read more of a response. An EOF before the end of the response fails the test."""
    chunk = sock.recv(65536)
    assert chunk, f"the server closed the connection in the middle of a response: {so_far!r}"
    return chunk


def _read_response(sock: socket.socket) -> bytes:
    """Read one response with a Content-Length body from a kept-alive connection."""
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += _recv(sock, reply)
    head, _, body = reply.partition(b"\r\n\r\n")
    length = int(_split(head + b"\r\n\r\n")[1][b"content-length"])
    while len(body) < length:
        body += _recv(sock, head + b"\r\n\r\n" + body)
    return head + b"\r\n\r\n" + body


@pytest.mark.parametrize(
    ("env", "extra_args"),
    [(_SHORT_TIMEOUTS, None), ({}, ["--client-request-timeout", "1"])],
    ids=["environment", "option"],
)
def test_a_partial_head_gets_408_and_a_close_after_the_head_timeout(make_server_project, env, extra_args):
    """A slow client cannot hold a connection with a head that does not end (slowloris)."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with (
        project.start(env=env, extra_args=extra_args) as server,
        socket.create_connection((server.host, server.port), timeout=10) as sock,
    ):
        sock.sendall(b"GET /plain HTTP/1.1\r\nHost: %s\r\n" % server.host.encode())
        reply, elapsed = _read_until_eof(sock)
    assert _split(reply)[0] == b"HTTP/1.1 408 Request Timeout", reply[:300]
    assert 0.5 < elapsed < 5, elapsed


def test_a_connection_with_no_byte_closes_after_the_head_timeout(make_server_project):
    """A client that connects and sends nothing cannot hold a file descriptor with no limit."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with (
        project.start(env=_SHORT_TIMEOUTS) as server,
        socket.create_connection((server.host, server.port), timeout=10) as sock,
    ):
        reply, elapsed = _read_until_eof(sock)
    assert reply == b""
    assert 0.5 < elapsed < 5, elapsed


def test_a_partial_second_head_on_a_kept_alive_connection_gets_408(make_server_project):
    project = make_server_project(api_module=app_module("http_semantics"))
    host = b"Host: %s\r\n"
    with (
        project.start(env=_SHORT_TIMEOUTS) as server,
        socket.create_connection((server.host, server.port), timeout=10) as sock,
    ):
        sock.sendall(b"GET /plain HTTP/1.1\r\n" + host % server.host.encode() + b"\r\n")
        first = _read_response(sock)
        sock.sendall(b"GET /plain HTTP/1.1\r\n" + host % server.host.encode())
        reply, elapsed = _read_until_eof(sock)
    assert _split(first)[0] == b"HTTP/1.1 200 OK", first[:300]
    assert _split(reply)[0] == b"HTTP/1.1 408 Request Timeout", reply[:300]
    assert 0.5 < elapsed < 5, elapsed


def test_an_idle_kept_alive_connection_closes_after_the_keep_alive_timeout(make_server_project):
    project = make_server_project(api_module=app_module("http_semantics"))
    with (
        project.start(env=_SHORT_TIMEOUTS) as server,
        socket.create_connection((server.host, server.port), timeout=10) as sock,
    ):
        sock.sendall(b"GET /plain HTTP/1.1\r\nHost: %s\r\n\r\n" % server.host.encode())
        first = _read_response(sock)
        rest, elapsed = _read_until_eof(sock)
    assert _split(first)[0] == b"HTTP/1.1 200 OK", first[:300]
    assert b"connection: close" not in first.lower()
    # The keep-alive timeout closes the connection with no response.
    assert rest == b""
    assert 0.5 < elapsed < 5, elapsed


def test_a_head_timeout_of_0_keeps_a_partial_head_open(make_server_project):
    """0 turns the head timeout off, as before Bolt had one."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with (
        project.start(env=_SHORT_TIMEOUTS, extra_args=["--client-request-timeout", "0"]) as server,
        socket.create_connection((server.host, server.port), timeout=2.5) as sock,
    ):
        sock.sendall(b"GET /plain HTTP/1.1\r\nHost: %s\r\n" % server.host.encode())
        with pytest.raises(TimeoutError):
            sock.recv(65536)
        sock.sendall(b"Connection: close\r\n\r\n")
        sock.settimeout(10)
        reply, _elapsed = _read_until_eof(sock)
    assert _split(reply)[0] == b"HTTP/1.1 200 OK", reply[:300]


def test_a_keep_alive_of_0_keeps_an_idle_connection_open(make_server_project):
    """0 turns the idle timeout off, as before Bolt had one."""
    project = make_server_project(api_module=app_module("http_semantics"))
    request = b"GET /plain HTTP/1.1\r\nHost: %s\r\n\r\n"
    with (
        project.start(env=_SHORT_TIMEOUTS, extra_args=["--keep-alive", "0"]) as server,
        socket.create_connection((server.host, server.port), timeout=2.5) as sock,
    ):
        sock.sendall(request % server.host.encode())
        first = _read_response(sock)
        with pytest.raises(TimeoutError):
            sock.recv(65536)
        sock.sendall(request % server.host.encode())
        second = _read_response(sock)
    assert _split(first)[0] == b"HTTP/1.1 200 OK", first[:300]
    assert _split(second)[0] == b"HTTP/1.1 200 OK", second[:300]


def test_a_slow_body_takes_longer_than_the_head_timeout(make_server_project):
    """The head timeout ends when the head is complete. The body has no timeout."""
    project = make_server_project(api_module=app_module("http_semantics"))
    body = b"0123456789"
    with (
        project.start(env=_SHORT_TIMEOUTS) as server,
        socket.create_connection((server.host, server.port), timeout=10) as sock,
    ):
        sock.sendall(
            b"POST /items HTTP/1.1\r\nHost: %s\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
            % (server.host.encode(), len(body))
        )
        start = time.monotonic()
        for index in range(len(body)):
            time.sleep(0.3)
            sock.sendall(body[index : index + 1])
        reply, _elapsed = _read_until_eof(sock)
    assert time.monotonic() - start > 2.5
    assert _split(reply)[0] == b"HTTP/1.1 200 OK", reply[:300]
    assert _split(reply)[2] == b'{"body":10}'


def test_a_handler_runs_longer_than_both_timeouts(make_server_project):
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start(env=_SHORT_TIMEOUTS) as server:
        reply = _http11(server, b"GET", b"/slow")
    assert _split(reply)[0] == b"HTTP/1.1 200 OK", reply[:300]
    assert _split(reply)[2] == b'{"slept":true}'


def test_a_streaming_response_runs_longer_than_both_timeouts(make_server_project):
    """The chunks come 1.5 s apart. No timeout applies while the response is sent."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start(env=_SHORT_TIMEOUTS) as server:
        start = time.monotonic()
        reply = _http11(server, b"GET", b"/stream")
    assert time.monotonic() - start > 2.5
    status, _headers, body = _split(reply)
    assert status == b"HTTP/1.1 200 OK", reply[:300]
    for index in range(3):
        assert b"chunk%d\n" % index in body, body


def test_an_idle_websocket_stays_open_longer_than_both_timeouts(make_server_project):
    project = make_server_project(api_module=app_module("http_semantics"))
    with (
        project.start(env=_SHORT_TIMEOUTS) as server,
        SimpleWebSocketClient(server.host, server.port, "/ws/echo") as websocket,
    ):
        time.sleep(2.5)
        websocket.send_text("still here")
        assert websocket.receive_text() == "still here"
