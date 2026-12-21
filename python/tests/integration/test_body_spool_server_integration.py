"""BOLT_BODY_SPOOL_THRESHOLD on a real socket.

A chunked body has no length, so the server learns it passed the threshold
mid-read and moves what it holds to a file. These tests write the chunks on a
socket with pauses, so that transition happens on the wire, and then check that
no spool file is left: after a body served, refused (413) or abandoned.
"""

from __future__ import annotations

import hashlib
import json
import socket
import time

import httpx
import pytest

from .apps import app_module

pytestmark = pytest.mark.server_integration

THRESHOLD = 1024
LIMIT = 64 * 1024


@pytest.fixture
def server(make_server_project, tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    project = make_server_project(
        api_module=app_module("body_spool"),
        settings_extra=f"BOLT_BODY_SPOOL_THRESHOLD = {THRESHOLD}\nBOLT_MAX_UPLOAD_SIZE = {LIMIT}\n",
    )
    with project.start(env={"TMPDIR": str(spool)}) as running:
        yield running


def _send_chunked(server, path: str, chunks: list[bytes], *, finish: bool = True) -> bytes:
    with socket.create_connection((server.host, server.port), timeout=10) as conn:
        conn.sendall(
            f"POST {path} HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
            "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n".encode()
        )
        for chunk in chunks:
            conn.sendall(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            time.sleep(0.05)
        if not finish:
            return b""
        conn.sendall(b"0\r\n\r\n")
        response = b""
        while data := conn.recv(65536):
            response += data
        return response


def _status_and_json(response: bytes) -> tuple[int, dict]:
    head, _, body = response.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    if b"transfer-encoding: chunked" in head.lower():
        decoded = b""
        while body:
            size_line, _, rest = body.partition(b"\r\n")
            size = int(size_line, 16)
            if size == 0:
                break
            decoded += rest[:size]
            body = rest[size + 2 :]
        body = decoded
    return status, json.loads(body) if body else {}


def _spool_files(server) -> list[str]:
    return httpx.get(server.url("/spool"), timeout=10).json()["files"]


def test_a_chunked_body_moves_to_a_file_mid_read_and_leaves_none(server):
    chunks = [bytes([65 + i]) * 600 for i in range(4)]
    status, body = _status_and_json(_send_chunked(server, "/raw", chunks))

    whole = b"".join(chunks)
    assert status == 200
    assert body == {"spooled": True, "size": len(whole), "sha256": hashlib.sha256(whole).hexdigest(), "same": True}
    assert _spool_files(server) == []


def test_a_typed_chunked_body_past_the_threshold_decodes(server):
    payload = {"name": "n" * 1500, "tags": ["a", "b"]}
    raw = json.dumps(payload).encode()
    chunks = [raw[i : i + 500] for i in range(0, len(raw), 500)]
    status, body = _status_and_json(_send_chunked(server, "/item", chunks))

    assert status == 200
    assert body == {"spooled": True, **payload}
    assert _spool_files(server) == []


def test_a_chunked_body_past_the_limit_is_a_413_and_leaves_no_file(server):
    chunks = [b"x" * 16 * 1024] * 5
    status, _ = _status_and_json(_send_chunked(server, "/raw", chunks))

    assert status == 413
    assert _spool_files(server) == []


def test_a_chunked_body_the_client_abandons_leaves_no_file(server):
    _send_chunked(server, "/raw", [b"y" * 800, b"y" * 800], finish=False)
    deadline = time.monotonic() + 5
    while (files := _spool_files(server)) and time.monotonic() < deadline:
        time.sleep(0.1)

    assert files == []
    # The server still serves.
    status, body = _status_and_json(_send_chunked(server, "/raw", [b"z" * 2000]))
    assert (status, body["spooled"]) == (200, True)
