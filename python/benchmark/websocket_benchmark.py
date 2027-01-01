"""Measure the Python echo handler and the Rust ping handler on a live connection."""

from __future__ import annotations

import base64
import os
from contextlib import closing

import pytest
from conftest import Connection, build_request
from pytest_codspeed.plugin import BenchmarkFixture

pytestmark = pytest.mark.server_integration


def upgrade(conn: Connection) -> None:
    headers = (
        ("Connection", "Upgrade"),
        ("Upgrade", "websocket"),
        ("Sec-WebSocket-Version", "13"),
        ("Sec-WebSocket-Key", base64.b64encode(os.urandom(16)).decode()),
    )
    status, _ = conn.send(build_request("GET", "/ws", headers), head=True)
    assert status == 101


def masked_frame(opcode: int, data: bytes) -> bytes:
    """Build a short client frame outside the timed round."""
    assert len(data) <= 125
    mask = os.urandom(4)
    payload = bytes(value ^ mask[i % 4] for i, value in enumerate(data))
    return bytes((0x80 | opcode, 0x80 | len(data))) + mask + payload


def send_round(conn: Connection, frames: bytes, expected: bytes) -> None:
    for _ in range(32):
        conn.sock.sendall(frames)
        while len(conn.buffer) < len(expected):
            conn._recv()
        if conn.buffer != expected:
            raise AssertionError(f"Unexpected WebSocket response: {conn.buffer[:80]!r}")
        conn.buffer = b""


@pytest.mark.parametrize(
    ("opcode", "reply", "count"),
    [pytest.param(1, 1, 1, id="text-echo"), pytest.param(9, 10, 32, id="ping-burst")],
)
def test_websocket(bench_server: Connection, benchmark: BenchmarkFixture, opcode: int, reply: int, count: int):
    payloads = [f"{i:032d}".encode() for i in range(count)]
    frames = b"".join(masked_frame(opcode, data) for data in payloads)
    expected = b"".join(bytes((0x80 | reply, len(data))) + data for data in payloads)
    with closing(Connection(bench_server.port)) as conn:
        upgrade(conn)
        send_round(conn, frames, expected)
        benchmark(send_round, conn, frames, expected)
        conn.sock.sendall(masked_frame(8, b""))
