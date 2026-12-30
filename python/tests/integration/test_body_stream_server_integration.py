"""``request.stream()`` on a real socket: partial bodies, limits, timeouts and connections."""

from __future__ import annotations

import hashlib
import socket
import time

import pytest

from .apps import app_module
from .helpers import create_server_project

pytestmark = pytest.mark.server_integration

LIMIT = 1_000_000
STREAM_ROUTES = [
    "/stream",
    "/sync",
    "/thread",
    "/common/async",
    "/common/sync",
    "/reader/async",
    "/reader/sync",
    "/dependency",
    "/sync-dependency",
    "/sync-dependency-nested",
    "/sync-dependency-mixed",
    "/view-sync",
]


def chunks(total: int, size: int = 10_000):
    for _ in range(total // size):
        yield b"x" * size


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    project = create_server_project(
        tmp_path_factory.mktemp("body_stream"),
        api_module=app_module("body_stream"),
        settings_extra=f"BOLT_MAX_UPLOAD_SIZE = {LIMIT}\nBOLT_BODY_STREAM_TIMEOUT = 1",
    )
    with project.start() as server:
        yield server


def connect(server, head: str, body: bytes = b"") -> socket.socket:
    sock = socket.create_connection((server.host, server.port))
    sock.settimeout(10)
    sock.sendall(head.replace("\n", "\r\n").encode() + b"\r\n\r\n" + body)
    return sock


def receive(sock: socket.socket, until: bytes = b"\r\n\r\n") -> bytes:
    data = b""
    while until not in data:
        part = sock.recv(65536)
        if not part:
            break
        data += part
    return data


def read_log(server) -> list[dict]:
    return server.request("GET", "/log").json()["log"]


def wait_for_entry(server, position: int, ready) -> dict:
    """The entry at ``position`` in the log of ``/stream``, when ``ready(entry)`` is true."""
    deadline = time.monotonic() + 5
    while not (entries := read_log(server)[position:]) or not ready(entries[0]):
        assert time.monotonic() < deadline, f"the handler did not get there: {entries}"
        time.sleep(0.05)
    return entries[0]


@pytest.mark.parametrize("path", STREAM_ROUTES)
def test_each_kind_of_handler(server, path):
    result = server.request("POST", path, content=chunks(500_000)).json()
    assert (result["size"], result["sha256"]) == (500_000, hashlib.sha256(b"x" * 500_000).hexdigest())

    # Declared length: refused before the handler. Chunked: refused in the stream.
    assert server.request("POST", path, content=b"x" * (LIMIT + 1)).status_code == 413
    assert server.request("POST", path, content=chunks(2 * LIMIT)).status_code == 413
    # No thread waits for a body.
    assert server.request("POST", path, content=b"abc").json()["size"] == 3


@pytest.mark.parametrize("path", ["/echo", "/echo-sync", "/view-echo", "/view-echo-sync"])
def test_a_response_streams_while_the_request_arrives(server, path):
    with connect(server, f"POST {path} HTTP/1.1\nHost: x\nContent-Length: 6", b"abc") as sock:
        assert b"ABC" in receive(sock, b"ABC")
        sock.sendall(b"def")
        assert b"DEF" in receive(sock, b"DEF")


@pytest.mark.parametrize(
    "path", ["/csrf-after-hook/async?deny=1", "/csrf-after-call/async", "/csrf/async", "/csrf-wrapped/async"]
)
def test_a_rejection_does_not_wait_for_a_form(server, path):
    """The first middleware, or the CSRF check of a request with no cookie, answers before the body arrives."""
    form = "Content-Type: application/x-www-form-urlencoded"
    with connect(server, f"POST {path} HTTP/1.1\nHost: x\n{form}\nContent-Length: 6", b"abc") as sock:
        assert receive(sock).startswith(b"HTTP/1.1 403")


@pytest.mark.parametrize(
    "path", ["/csrf/async", "/csrf-after-hook/async", "/csrf-after-call/async", "/csrf-wrapped/async"]
)
def test_the_csrf_check_keeps_the_stream_of_another_content_type(server, path):
    token = "a" * 32
    headers = {
        "content-type": "application/x-www-form-urlencoded-extra",
        "cookie": f"csrftoken={token}",
        "x-csrftoken": token,
    }
    result = server.request("POST", path, content=chunks(500_000), headers=headers).json()
    assert result["size"] == 500_000
    assert result["chunks"] > 1


def test_a_cancelled_read_loses_no_bytes(server):
    body = [bytes([number % 256]) * 997 for number in range(300)]

    def slow():
        for number, chunk in enumerate(body):
            if number % 20 == 0:
                time.sleep(0.002)
            yield chunk

    result = server.request("POST", "/cancelled-reads", content=slow()).json()
    assert result["cancelled"] > 0
    assert (result["size"], result["sha256"]) == (997 * 300, hashlib.sha256(b"".join(body)).hexdigest())


def test_a_cancelled_read_with_a_default(server):
    with connect(server, "POST /cancelled-default HTTP/1.1\nHost: x\nContent-Length: 3") as sock:
        time.sleep(0.2)
        sock.sendall(b"abc")
        data = receive(sock, b"}")
        assert b'"timed_out":true' in data and b'"size":3' in data


def test_a_form_behind_middleware_that_does_not_read_it_arrives_in_chunks(server):
    form = {"content-type": "multipart/form-data; boundary=x"}
    result = server.request("POST", "/common/async", content=chunks(500_000), headers=form).json()
    assert result["size"] == 500_000
    assert result["chunks"] > 1


def test_the_handler_gets_an_exception_when_the_client_goes_away(server):
    position = len(read_log(server))
    with connect(server, "POST /stream HTTP/1.1\nHost: x\nContent-Length: 1000", b"abc"):
        wait_for_entry(server, position, lambda entry: entry["size"] == 3)
    entry = wait_for_entry(server, position, lambda entry: entry["outcome"] != "running")
    assert entry == {"outcome": "ClientDisconnect", "size": 3}


@pytest.mark.parametrize("path", ["/stream", "/sync", "/common/sync", "/reader/async"])
def test_a_client_that_stops_gets_a_408(server, path):
    with connect(server, f"POST {path} HTTP/1.1\nHost: x\nContent-Length: 1000", b"abc") as sock:
        # The rest of this body could be read as the next request, so the connection closes.
        assert receive(sock, b"no more bytes").startswith(b"HTTP/1.1 408")


@pytest.mark.parametrize("path", ["/echo", "/echo-sync"])
@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_an_upload_that_fails_in_a_started_response_cuts_the_connection(server, path, encoding):
    """The status is sent. With a normal end, the client would take a short body as complete."""
    head = f"POST {path} HTTP/1.1\nHost: x\nAccept-Encoding: {encoding}\nContent-Length: 1000"
    with connect(server, head, b"abc") as sock:
        data = receive(sock, b"\r\n0\r\n\r\n")
    assert data.startswith(b"HTTP/1.1 200")
    assert not data.endswith(b"\r\n0\r\n\r\n")


def test_a_generator_that_handles_a_failed_upload_ends_its_response(server):
    with connect(server, "POST /echo-until-timeout HTTP/1.1\nHost: x\nContent-Length: 1000", b"abc") as sock:
        data = receive(sock, b"\r\n0\r\n\r\n")
    assert b"TIMEOUT" in data
    assert data.endswith(b"\r\n0\r\n\r\n")


def test_a_connection_stays_usable_after_a_chunked_body_over_the_limit(server):
    with connect(server, "POST /stream HTTP/1.1\nHost: x\nTransfer-Encoding: chunked") as sock:
        for chunk in chunks(2 * LIMIT):
            sock.sendall(b"2710\r\n" + chunk + b"\r\n")
        sock.sendall(b"0\r\n\r\n")
        assert receive(sock).startswith(b"HTTP/1.1 413")
        sock.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b'{"status":"ok"}' in receive(sock, b'{"status":"ok"}')


def test_the_time_of_a_slow_handler_does_not_count(server):
    response = server.request("POST", "/stream?delay=0.3", content=chunks(900_000, 100_000))
    assert (response.status_code, response.json()["size"]) == (200, 900_000)


def test_a_read_after_the_limit_raises_again(server):
    assert server.request("POST", "/again-after-413", content=chunks(2 * LIMIT)).json() == {"raised": 3}


@pytest.mark.parametrize(("path", "status"), [("/early", b"200"), ("/raise", b"500")])
def test_a_handler_that_stops_early(server, path, status):
    """actix-http discards the rest of a chunked body, so the connection stays open."""
    head = f"POST {path} HTTP/1.1\nHost: x\nTransfer-Encoding: chunked"
    with connect(server, head) as sock:
        for chunk in chunks(5_000_000):
            sock.sendall(b"2710\r\n" + chunk + b"\r\n")
        sock.sendall(b"0\r\n\r\n")
        assert receive(sock).startswith(b"HTTP/1.1 " + status)
        sock.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b'{"status":"ok"}' in receive(sock, b'{"status":"ok"}')
