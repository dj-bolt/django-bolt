"""A real server answers requests that TestClient cannot send.

TestClient sends no HTTP/1.0, no target ``*``, no method outside the
methods of Bolt, and no request without a Host or with two. It also skips the
parser of actix-http. These tests send raw bytes to runbolt.
"""

from __future__ import annotations

import socket
import time

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient

pytestmark = pytest.mark.server_integration

_UPGRADE = b"Connection: upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"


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


@pytest.mark.parametrize("path", [b"/items", b"/nowhere", b"/mounted/x", b"/ws"])
def test_http10_request_ignores_the_upgrade_header(make_server_project, path):
    """RFC 9110 section 7.8: a server ignores Upgrade in an HTTP/1.0 request.

    The request gets the answer of the same request with no Upgrade, also on a
    WebSocket route. The body of the request is empty, so no read waits for EOF.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        plain = _send(server, b"GET %s HTTP/1.0\r\n\r\n" % path)
        upgrade = _send(server, b"GET %s HTTP/1.0\r\n%s\r\n" % (path, _UPGRADE))
    assert not _split(plain)[0].endswith(b"101 Switching Protocols"), plain[:200]
    assert _split(upgrade)[0] == _split(plain)[0], upgrade[:300]
    assert _split(upgrade)[2] == _split(plain)[2], upgrade[:300]


def test_http11_upgrade_on_a_websocket_route_still_switches(make_server_project):
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server, socket.create_connection((server.host, server.port), timeout=5) as sock:
        sock.sendall(b"GET /ws HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (server.host.encode(), _UPGRADE))
        reply = sock.recv(65536)
    assert reply.startswith(b"HTTP/1.1 101 Switching Protocols"), reply[:200]


@pytest.mark.parametrize("path", [b"/ws/echo", b"/ws/echo/", b"/mounted/x"])
@pytest.mark.parametrize(
    ("framing", "body"),
    [(b"Content-Length: 1\r\n", b"x"), (b"Transfer-Encoding: chunked\r\n", b"1\r\nx\r\n0\r\n\r\n")],
    ids=["content-length", "chunked"],
)
def test_a_handshake_with_a_body_gets_a_400_and_a_close(make_server_project, path, framing, body):
    """actix-http gives such a body to the handler, and not the frames after it. A 101 would give a dead WebSocket."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        reply = _send(
            server, b"GET %s HTTP/1.1\r\nHost: %s\r\n%s%s\r\n%s" % (path, server.host.encode(), _UPGRADE, framing, body)
        )
    assert _split(reply)[0] == b"HTTP/1.1 400 Bad Request", reply[:200]


@pytest.mark.parametrize(
    ("path", "status"),
    [
        (b"/nowhere", b"404 Not Found"),
        # A GET route at the path does not take the handshake.
        (b"/plain", b"404 Not Found"),
        # The mounted app returns before it accepts.
        (b"/mounted/x", b"403 Forbidden"),
    ],
)
def test_http11_upgrade_with_no_websocket_route_gets_a_status_and_a_close(make_server_project, path, status):
    """RFC 6455 section 4.2.2: the server refuses the handshake with an HTTP status, and sends no 101.

    The request has no ``Connection: close``. The server closes the connection, so no read waits.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        reply = _send(server, b"GET %s HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (path, server.host.encode(), _UPGRADE))
    status_line, headers, _body = _split(reply)
    assert status_line == b"HTTP/1.1 " + status, reply[:300]
    assert headers[b"connection"] == b"close"


def test_http11_upgrade_with_a_trailing_slash_finds_the_websocket_route(make_server_project):
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server, socket.create_connection((server.host, server.port), timeout=5) as sock:
        sock.sendall(b"GET /ws/ HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (server.host.encode(), _UPGRADE))
        reply = sock.recv(65536)
    assert reply.startswith(b"HTTP/1.1 101 Switching Protocols"), reply[:200]


@pytest.mark.parametrize(
    ("request_line", "headers", "body", "expected"),
    [
        # Not a handshake: a POST.
        (b"POST /items HTTP/1.1", _UPGRADE + b"Content-Length: 3\r\n", b"abc", b'{"body":3}'),
        # Not a handshake: no `Connection: upgrade`. actix-http finds the end of the body, so the connection could stay open.
        (b"GET /items HTTP/1.1", b"Upgrade: websocket\r\nConnection: close\r\n", b"", b'{"body":0}'),
        (
            b"POST /items HTTP/1.1",
            b"Upgrade: websocket\r\nContent-Length: 3\r\nConnection: close\r\n",
            b"abc",
            b'{"body":3}',
        ),
        (
            b"POST /items HTTP/1.1",
            b"Upgrade: websocket\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n",
            b"3\r\nabc\r\n0\r\n\r\n",
            b'{"body":3}',
        ),
        (b"POST /items HTTP/1.0", _UPGRADE + b"Content-Length: 3\r\n", b"abc", b'{"body":3}'),
        (b"POST /mounted/x HTTP/1.1", _UPGRADE + b"Content-Length: 3\r\n", b"abc", b"POST"),
    ],
    ids=["post", "get-no-connection-upgrade", "post-no-connection-upgrade", "chunked", "http10-post", "mount"],
)
def test_a_request_with_upgrade_that_is_no_handshake_is_an_http_request(
    make_server_project, request_line, headers, body, expected
):
    """RFC 9110 section 7.8: the server ignores Upgrade. The body has its declared length.

    With `Connection: upgrade`, the server closes the connection after the response, so no read waits.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        reply = _send(server, b"%s\r\nHost: %s\r\n%s\r\n%s" % (request_line, server.host.encode(), headers, body))
    status_line, _headers, reply_body = _split(reply)
    assert status_line.endswith(b" 200 OK"), reply[:300]
    assert reply_body == expected


def test_a_request_after_a_body_with_upgrade_uses_the_same_connection(make_server_project):
    """The body ends after Content-Length bytes. The next bytes are the next request, not a part of the body."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        host = server.host.encode()
        reply = _send(
            server,
            b"POST /items HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nContent-Length: 3\r\n\r\nabc"
            b"POST /items HTTP/1.1\r\nHost: %s\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhello" % (host, host),
        )
    assert reply.count(b"HTTP/1.1 200 OK") == 2, reply
    assert reply.index(b'{"body":3}') < reply.index(b'{"body":5}')


def test_a_multipart_request_with_upgrade_is_an_http_request(make_server_project):
    """The multipart reader reads the body again after its end. The worker must not stop."""
    project = make_server_project(api_module=app_module("http_semantics"))
    body = (
        b'--XX\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\nhello\r\n--XX--\r\n"
    )
    head = (
        b"Upgrade: websocket\r\nConnection: close\r\n"
        b"Content-Type: multipart/form-data; boundary=XX\r\nContent-Length: %d\r\n" % len(body)
    )
    with project.start() as server:
        reply = _send(server, b"POST /upload HTTP/1.1\r\nHost: %s\r\n%s\r\n%s" % (server.host.encode(), head, body))
        after = _http11(server, b"GET", b"/plain")
    assert _split(reply)[0] == b"HTTP/1.1 200 OK", reply[:300]
    assert _split(reply)[2] == b'{"sizes":[5]}'
    assert _split(after)[0] == b"HTTP/1.1 200 OK", after[:300]


@pytest.mark.parametrize(
    "extra",
    [b"", b"Origin: https://a.example\r\nAccess-Control-Request-Method: POST\r\n"],
    ids=["plain", "preflight-headers"],
)
def test_options_asterisk_gets_204_with_the_methods_of_the_server(make_server_project, extra):
    """RFC 9110 section 9.3.7: ``OPTIONS *`` asks about the server, not a resource."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        reply = _http11(server, b"OPTIONS", b"*", extra)
    status, headers, body = _split(reply)
    assert status == b"HTTP/1.1 204 No Content", reply[:300]
    assert headers[b"allow"] == b"GET, POST, OPTIONS"
    assert body == b""


@pytest.mark.parametrize("method", [b"FOO", b"get", b"TRACE", b"CONNECT", b"X" * 4096])
def test_a_method_that_bolt_cannot_route_gets_501(make_server_project, method):
    """RFC 9110 section 15.6.2: a server that does not know the method answers 501.

    A known method with no route on the path keeps 405 with ``Allow``.
    A mounted app gets each method, as Bolt cannot route it.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        route_path = _http11(server, method, b"/items")
        no_path = _http11(server, method, b"/nowhere")
        known = _http11(server, b"PUT", b"/items")
        mounted = _http11(server, b"PROPFIND", b"/mounted/x")
    assert _split(route_path)[0] == b"HTTP/1.1 501 Not Implemented", route_path[:300]
    assert _split(no_path)[0] == b"HTTP/1.1 501 Not Implemented", no_path[:300]
    assert _split(known)[0] == b"HTTP/1.1 405 Method Not Allowed", known[:300]
    assert _split(known)[1][b"allow"] == b"GET, POST, OPTIONS"
    assert _split(mounted)[0] == b"HTTP/1.1 200 OK", mounted[:300]
    assert _split(mounted)[2] == b"PROPFIND"


def test_connect_to_a_mount_gets_501_and_a_close(make_server_project):
    """CONNECT asks for a tunnel. No mounted app gets it, and the server closes the connection."""
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        # No `Connection: close`: the server closes, as it reads no tunnel bytes.
        reply = _send(server, b"CONNECT /mounted/x HTTP/1.1\r\nHost: %s\r\n\r\n" % server.host.encode())
    assert _split(reply)[0] == b"HTTP/1.1 501 Not Implemented", reply[:300]


def test_options_asterisk_and_501_do_not_run_the_middleware_of_the_api(make_server_project):
    """The middleware of the API gets a 404 of Rust, but not these server-wide answers."""
    project = make_server_project(api_module=app_module("rust_answer_middleware"))
    with project.start(startup_path="/health") as server:
        not_found = _split(_http11(server, b"GET", b"/no-route"))
        asterisk = _split(_http11(server, b"OPTIONS", b"*"))
        unknown = _split(_http11(server, b"FOO", b"/open"))
    assert not_found[0].endswith(b" 404 Not Found")
    assert not_found[1].get(b"x-tenant") == b"acme"
    assert asterisk[0] == b"HTTP/1.1 204 No Content"
    assert b"x-tenant" not in asterisk[1]
    assert unknown[0] == b"HTTP/1.1 501 Not Implemented"
    assert b"x-tenant" not in unknown[1]


@pytest.mark.parametrize(
    ("head", "status"),
    [
        (b"GET /plain HTTP/1.1\r\nHost: user@localhost\r\n", b"400"),
        (b"GET /plain HTTP/1.1\r\nHost: localhost/path\r\n", b"400"),
        (b"GET /plain HTTP/1.1\r\nHost: localhost, other.example\r\n", b"400"),
        (b"GET /plain HTTP/1.1\r\nHost: \r\n", b"400"),
        # actix-http refuses no Host and two Host lines in HTTP/1.1.
        (b"GET /plain HTTP/1.1\r\n", b"400"),
        (b"GET /plain HTTP/1.1\r\nHost: localhost\r\nHost: localhost\r\n", b"400"),
        (b"GET /plain HTTP/1.0\r\n", b"200"),
        (b"GET /plain HTTP/1.0\r\nHost: user@localhost\r\n", b"400"),
        (b"GET /plain HTTP/1.1\r\nHost: localhost:8000\r\n", b"200"),
        (b"GET /plain HTTP/1.1\r\nHost: my_service\r\n", b"200"),
        (b"GET /plain HTTP/1.1\r\nHost: [::1]:8000\r\n", b"200"),
        (b"GET http://localhost/plain HTTP/1.1\r\nHost: user@localhost\r\n", b"400"),
        (b"GET /nowhere HTTP/1.1\r\nHost: user@localhost\r\n", b"400"),
        (b"GET /mounted/x HTTP/1.1\r\nHost: user@localhost\r\n", b"400"),
        (b"GET /ws HTTP/1.1\r\nHost: user@localhost\r\n" + _UPGRADE, b"400"),
    ],
)
def test_the_server_answers_400_to_an_invalid_host(make_server_project, head, status):
    """RFC 9112, section 3.2: a server must answer 400 to an HTTP/1.1 request
    with no Host, with two, or with an invalid value. HTTP/1.0 needs no Host.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        reply = _send(server, head + b"Connection: close\r\n\r\n")
    assert _split(reply)[0].split(b" ")[1] == status, reply[:300]


# (request line, Host line or None, status). The server sees no Host when the line is None.
_ABSOLUTE_FORM = [
    # RFC 9112, section 3.2.2: Bolt answers 400 when the target names another host than Host.
    (b"GET http://other.example/plain HTTP/1.1", b"localhost", b"400"),
    (b"GET http://other.example/nowhere HTTP/1.1", b"localhost", b"400"),
    (b"GET http://other.example/mounted/x HTTP/1.1", b"localhost", b"400"),
    (b"GET http://localhost/plain HTTP/1.1", b"other.example", b"400"),
    (b"GET http://localhost:8000/plain HTTP/1.1", b"localhost", b"400"),
    (b"GET http://localhost/plain HTTP/1.1", b"localhost:8000", b"400"),
    (b"GET http://localhost:443/plain HTTP/1.1", b"localhost", b"400"),
    (b"GET https://localhost:80/plain HTTP/1.1", b"localhost", b"400"),
    (b"GET http://localhost:080/plain HTTP/1.1", b"localhost:80", b"400"),
    (b"GET http://user@localhost/plain HTTP/1.1", b"localhost", b"400"),
    (b"GET http://local_host%zz/plain HTTP/1.1", b"localhost", b"400"),
    (b"GET http://other.example/plain HTTP/1.0", b"localhost", b"400"),
    # The same host: case does not matter, and the default port of the scheme is no port.
    (b"GET http://localhost/plain HTTP/1.1", b"localhost", b"200"),
    (b"GET http://LocalHost/plain HTTP/1.1", b"localhost", b"200"),
    (b"GET http://localhost:80/plain HTTP/1.1", b"localhost", b"200"),
    (b"GET http://localhost/plain HTTP/1.1", b"localhost:80", b"200"),
    (b"GET http://localhost:/plain HTTP/1.1", b"localhost", b"200"),
    (b"GET https://localhost:443/plain HTTP/1.1", b"localhost", b"200"),
    (b"GET https://localhost/plain HTTP/1.1", b"localhost:443", b"200"),
    (b"GET http://[::1]:8000/plain HTTP/1.1", b"[::1]:8000", b"200"),
    (b"GET http://localhost:8000/mounted/x HTTP/1.1", b"localhost:8000", b"200"),
    # HTTP/1.1 needs a Host (actix-http). HTTP/1.0 does not, so the target has nothing to disagree with.
    (b"GET http://localhost/plain HTTP/1.1", None, b"400"),
    (b"GET http://localhost/plain HTTP/1.0", None, b"200"),
    # The asterisk form and the authority form of CONNECT have no path. The check does not apply.
    (b"OPTIONS * HTTP/1.1", b"localhost", b"204"),
    (b"CONNECT other.example:443 HTTP/1.1", b"localhost", b"501"),
]


def test_an_absolute_form_target_must_name_the_host_of_the_host_header(make_server_project):
    """RFC 9112, section 3.2.2: a target with an authority and a different Host gets 400.

    Django and a mounted app read the host from Host, and actix routes by the
    path of the target. Thus a proxy that routes by the target authority and
    Bolt could see two different hosts in one request.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        for line, host, status in _ABSOLUTE_FORM:
            host_line = b"" if host is None else b"Host: %s\r\n" % host
            reply = _send(server, line + b"\r\n" + host_line + b"Connection: close\r\n\r\n")
            assert _split(reply)[0].split(b" ")[1] == status, (line, host, reply[:300])
            # actix-http refuses no Host in HTTP/1.1, a bad escape and a user name with no body. Bolt refuses the others.
            if status == b"400" and host is not None and b"%zz" not in line and b"user@" not in line:
                assert _split(reply)[2] == b'{"detail":"Invalid request target"}', (line, host, reply[:300])
        # The 400 of the check goes through a WebSocket route too.
        reply = _send(server, b"GET http://other.example/ws HTTP/1.1\r\nHost: localhost\r\n" + _UPGRADE + b"\r\n")
        assert _split(reply)[0].split(b" ")[1] == b"400", reply[:300]


_BIG = b"X-Big: %s\r\n" % (b"x" * 9000)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        # Bolt has no header size limit of its own by default. The old default of 8192 bytes refused this.
        (_BIG, b"200"),
        # actix-http gives 431 to a request with more than 96 headers.
        (b"".join(b"X-%d: 1\r\n" % index for index in range(100)), b"431"),
    ],
    ids=["9-kb-value", "over-the-count-of-actix"],
)
def test_the_default_header_limits_are_the_limits_of_actix_http(make_server_project, headers, status):
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        reply = _http11(server, b"GET", b"/plain", headers)
    assert _split(reply)[0].split(b" ")[1] == status, reply[:300]


def test_bolt_max_header_size_gives_431_on_each_path_and_keeps_the_connection(make_server_project):
    """With the setting, the first step of each request checks each value: routes, mounts, WebSocket and 404s."""
    project = make_server_project(api_module=app_module("http_semantics"), settings_extra="BOLT_MAX_HEADER_SIZE = 8192")
    with project.start() as server:
        host = server.host.encode()
        for target, extra in [(b"/plain", b""), (b"/nowhere", b""), (b"/mounted/x", b""), (b"/ws", _UPGRADE)]:
            at_limit = _http11(server, b"GET", target, extra + b"X-Big: %s\r\n" % (b"x" * 8192))
            assert _split(at_limit)[0].split(b" ")[1] != b"431", (target, at_limit[:300])
            over = _http11(server, b"GET", target, extra + b"X-Big: %s\r\n" % (b"x" * 8193))
            status, headers, body = _split(over)
            assert status == b"HTTP/1.1 431 Request Header Fields Too Large", (target, over[:300])
            assert body == b'{"detail":"Header value too large (max 8192 bytes)"}'
        # Bolt read the whole head, so the connection stays open for the next request.
        with socket.create_connection((server.host, server.port), timeout=5) as sock:
            sock.sendall(b"GET /plain HTTP/1.1\r\nHost: %s\r\nX-Big: %s\r\n\r\n" % (host, b"x" * 8193))
            assert _read_response(sock).startswith(b"HTTP/1.1 431 ")
            sock.sendall(b"GET /plain HTTP/1.1\r\nHost: %s\r\n\r\n" % host)
            assert _read_response(sock).startswith(b"HTTP/1.1 200 ")


def test_actix_http_gives_431_to_a_head_of_128_kib(make_server_project):
    """actix-http reads at most 128 KiB of a head. The client sends exactly that
    much with no end of the head, so the server has no unread bytes when it closes.
    """
    project = make_server_project(api_module=app_module("http_semantics"))
    with project.start() as server:
        start = b"GET /plain HTTP/1.1\r\nHost: %s\r\nX-Big: " % server.host.encode()
        reply = _send(server, start + b"x" * (131_072 - len(start)))
    assert _split(reply)[0] == b"HTTP/1.1 431 Request Header Fields Too Large", reply[:300]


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
