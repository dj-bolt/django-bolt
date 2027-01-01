"""WebSocket frames on a real socket: fragments, protocol errors and close codes.

The WebSocket test client sends whole messages, not frames, so these cases
need a raw socket. The case numbers are those of the Autobahn|Testsuite.
"""

from __future__ import annotations

import secrets
import socket
import time
from contextlib import closing, suppress

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, create_server_project

TEXT, BINARY, CONTINUATION, CLOSE, PING, PONG = 0x1, 0x2, 0x0, 0x8, 0x9, 0xA

# The limit of a message, for frames and for joined fragments.
MAX_MESSAGE_SIZE = 64


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    project = create_server_project(tmp_path_factory.mktemp("ws_frames"), api_module=app_module("ws_frames"))
    with project.start(env={"DJANGO_BOLT_WS_MAX_MESSAGE_SIZE": str(MAX_MESSAGE_SIZE)}) as running:
        yield running


# The close grace time of the server (`CLOSE_GRACE` in crates/bolt-websocket/src/connection.rs).
CLOSE_GRACE = 1.0

encode = SimpleWebSocketClient.encode_frame


def connect(server, path: str = "/ws/echo") -> tuple[SimpleWebSocketClient, str]:
    conn = secrets.token_hex(8)
    websocket = SimpleWebSocketClient(server.host, server.port, f"{path}?conn={conn}")
    websocket.connect()
    return websocket, conn


def send_in_one_write(websocket: SimpleWebSocketClient, *frames: bytes) -> None:
    """Send the frames in one write, so the server reads them together."""
    websocket._require_socket().sendall(b"".join(frames))


def assert_connection_ends(websocket: SimpleWebSocketClient) -> None:
    """The server sends nothing after its close frame and closes the TCP connection."""
    sock = websocket._require_socket()
    sock.settimeout(5)
    with suppress(ConnectionResetError):
        assert sock.recv(1) == b""


def next_frame(websocket: SimpleWebSocketClient) -> tuple[int, bytes]:
    """The next frame that is not a heartbeat ping of the server."""
    while True:
        opcode, payload = websocket._receive_frame()
        if opcode != PING:
            return opcode, payload


def assert_closed(server, websocket: SimpleWebSocketClient, conn: str, code: int) -> None:
    """The client gets a close frame with `code`, and the handler gets the same code."""
    try:
        opcode, payload = next_frame(websocket)
    finally:
        websocket.close()
    assert opcode == CLOSE
    assert int.from_bytes(payload[:2], "big") == code
    assert server.wait_for_json(f"/closes/{conn}", lambda _body: True) == {"code": code}


@pytest.mark.server_integration
def test_fragmented_text_is_joined(server):
    """Autobahn 5.3."""
    websocket, _conn = connect(server)
    with closing(websocket):
        websocket._send_frame(TEXT, b"Hello, ", fin=False)
        websocket._send_frame(CONTINUATION, b"wor", fin=False)
        websocket._send_frame(CONTINUATION, b"ld")
        assert next_frame(websocket) == (TEXT, b"Hello, world")


@pytest.mark.server_integration
def test_fragmented_binary_is_joined(server):
    """Autobahn 5.4 with binary data."""
    websocket, _conn = connect(server)
    with closing(websocket):
        websocket._send_frame(BINARY, b"\x00\xff", fin=False)
        websocket._send_frame(CONTINUATION, b"\xfe")
        assert next_frame(websocket) == (BINARY, b"\x00\xff\xfe")


@pytest.mark.server_integration
def test_empty_fragments_are_joined(server):
    """Autobahn 5.x sends fragments with no payload."""
    websocket, _conn = connect(server)
    with closing(websocket):
        websocket._send_frame(TEXT, b"", fin=False)
        websocket._send_frame(CONTINUATION, b"a", fin=False)
        websocket._send_frame(CONTINUATION, b"", fin=False)
        websocket._send_frame(CONTINUATION, b"")
        assert next_frame(websocket) == (TEXT, b"a")


@pytest.mark.server_integration
def test_ping_between_fragments_gets_a_pong(server):
    """Autobahn 5.6: a control frame can come between the fragments of a message."""
    websocket, _conn = connect(server)
    with closing(websocket):
        websocket._send_frame(TEXT, b"frag", fin=False)
        websocket._send_frame(PING, b"ping")
        assert next_frame(websocket) == (PONG, b"ping")
        websocket._send_frame(CONTINUATION, b"ment")
        assert next_frame(websocket) == (TEXT, b"fragment")


@pytest.mark.server_integration
def test_buffered_pings_preserve_fragments_and_the_close(server):
    websocket, conn = connect(server)
    payloads = [bytes([i]) for i in range(33)]
    send_in_one_write(
        websocket,
        encode(TEXT, b"frag", fin=False),
        *(encode(PING, data) for data in payloads),
        encode(CONTINUATION, b"ment"),
        encode(CLOSE, (4000).to_bytes(2, "big")),
    )
    for data in payloads:
        assert next_frame(websocket) == (PONG, data)
    assert next_frame(websocket) == (TEXT, b"fragment")
    assert_closed(server, websocket, conn, 4000)


@pytest.mark.server_integration
def test_character_split_over_fragments_is_valid(server):
    """Autobahn 6.2.x: a fragment boundary can cut a character."""
    data = "κόσμε €".encode()
    websocket, _conn = connect(server)
    with closing(websocket):
        websocket._send_frame(TEXT, data[:2], fin=False)
        for index in range(2, len(data) - 1):
            websocket._send_frame(CONTINUATION, data[index : index + 1], fin=False)
        websocket._send_frame(CONTINUATION, data[-1:])
        assert next_frame(websocket) == (TEXT, data)


@pytest.mark.server_integration
def test_continuation_with_no_message_closes_with_1002(server):
    """Autobahn 5.9."""
    websocket, conn = connect(server)
    websocket._send_frame(CONTINUATION, b"orphan")
    assert_closed(server, websocket, conn, 1002)


@pytest.mark.server_integration
def test_new_message_inside_a_message_closes_with_1002(server):
    """Autobahn 5.15: RFC 6455 5.4 does not let two messages mix."""
    websocket, conn = connect(server)
    websocket._send_frame(TEXT, b"one", fin=False)
    websocket._send_frame(TEXT, b"two")
    assert_closed(server, websocket, conn, 1002)


@pytest.mark.server_integration
def test_invalid_utf8_in_a_fragment_closes_with_1007_before_the_message_ends(server):
    """Autobahn 6.4.1: the close comes before the client sends the last fragment."""
    websocket, conn = connect(server)
    websocket._send_frame(TEXT, "κόσμε".encode(), fin=False)
    websocket._send_frame(CONTINUATION, b"\xf4\x90\x80\x80", fin=False)
    assert_closed(server, websocket, conn, 1007)


@pytest.mark.server_integration
def test_fragmented_text_that_ends_inside_a_character_closes_with_1007(server):
    websocket, conn = connect(server)
    websocket._send_frame(TEXT, b"a\xe2\x82", fin=False)
    websocket._send_frame(CONTINUATION, b"")
    assert_closed(server, websocket, conn, 1007)


@pytest.mark.server_integration
def test_invalid_utf8_in_a_text_frame_closes_with_1007(server):
    """Autobahn 6.6.1 and the other single-frame cases of section 6."""
    websocket, conn = connect(server)
    websocket._send_frame(TEXT, b"\xce\xba\xe1\xbd\xb9\xcf\x83\xce\xbc\xce\xb5\xed\xa0\x80")
    assert_closed(server, websocket, conn, 1007)


@pytest.mark.server_integration
def test_reserved_bit_closes_with_1002(server):
    """Autobahn 3.1: no extension defines the reserved bits."""
    websocket, conn = connect(server)
    websocket._send_frame(TEXT, b"hello", rsv=0b100)
    assert_closed(server, websocket, conn, 1002)


@pytest.mark.server_integration
def test_frame_over_the_limit_closes_with_1009(server):
    websocket, conn = connect(server)
    websocket._send_frame(BINARY, b"x" * (MAX_MESSAGE_SIZE + 1))
    assert_closed(server, websocket, conn, 1009)


@pytest.mark.server_integration
def test_message_of_the_limit_is_delivered(server):
    websocket, _conn = connect(server)
    with closing(websocket):
        websocket._send_frame(TEXT, b"x" * (MAX_MESSAGE_SIZE // 2), fin=False)
        websocket._send_frame(CONTINUATION, b"y" * (MAX_MESSAGE_SIZE // 2))
        assert next_frame(websocket) == (TEXT, b"x" * (MAX_MESSAGE_SIZE // 2) + b"y" * (MAX_MESSAGE_SIZE // 2))


@pytest.mark.server_integration
def test_fragments_over_the_limit_close_with_1009(server):
    """Each fragment is below the limit, but the joined message is not."""
    websocket, conn = connect(server)
    websocket._send_frame(BINARY, b"x" * (MAX_MESSAGE_SIZE // 2), fin=False)
    websocket._send_frame(CONTINUATION, b"x" * (MAX_MESSAGE_SIZE // 2), fin=False)
    websocket._send_frame(CONTINUATION, b"x", fin=False)
    assert_closed(server, websocket, conn, 1009)


@pytest.mark.server_integration
@pytest.mark.parametrize(
    "violation",
    [
        pytest.param(encode(TEXT, b"two", rsv=0b100), id="reserved-bit-3.2"),
        pytest.param(encode(0x3, b"two"), id="unknown-opcode-4.1.3"),
        pytest.param(encode(TEXT, b"two", fin=False) + encode(TEXT, b"three"), id="message-inside-a-message-5.15"),
        pytest.param(encode(CONTINUATION, b"two"), id="continuation-with-no-message"),
    ],
)
def test_the_reply_to_a_message_goes_before_the_close_of_a_protocol_error(server, violation):
    """Autobahn 3.2, 4.1.3 and 5.15: the violation comes in the same read as a valid message."""
    websocket, conn = connect(server)
    send_in_one_write(websocket, encode(TEXT, b"one"), violation)
    assert next_frame(websocket) == (TEXT, b"one")
    assert_closed(server, websocket, conn, 1002)


@pytest.mark.server_integration
def test_the_reply_to_a_message_goes_before_the_close_of_invalid_utf8(server):
    websocket, conn = connect(server)
    send_in_one_write(websocket, encode(TEXT, b"one"), encode(TEXT, b"\xff"))
    assert next_frame(websocket) == (TEXT, b"one")
    assert_closed(server, websocket, conn, 1007)


@pytest.mark.server_integration
def test_the_reply_to_a_message_goes_before_the_echo_of_a_client_close(server):
    """Autobahn 7.1.6: a message, then a close, then a frame that the server ignores."""
    websocket, conn = connect(server)
    close = encode(CLOSE, (1000).to_bytes(2, "big") + b"bye")
    send_in_one_write(websocket, encode(TEXT, b"one"), close, encode(PING, b"late"))
    assert next_frame(websocket) == (TEXT, b"one")
    assert next_frame(websocket) == (CLOSE, (1000).to_bytes(2, "big") + b"bye")
    assert_connection_ends(websocket)
    websocket.close()
    assert server.wait_for_json(f"/closes/{conn}", lambda _body: True) == {"code": 1000}


@pytest.mark.server_integration
def test_a_slow_handler_gets_the_close_after_the_grace_time(server):
    websocket, _conn = connect(server, "/ws/slow")
    with closing(websocket):
        start = time.monotonic()
        send_in_one_write(websocket, encode(TEXT, b"one"), encode(TEXT, b"two", rsv=0b100))
        # The handler replies after 3 s. The close does not wait for it.
        opcode, payload = next_frame(websocket)
        elapsed = time.monotonic() - start
        assert (opcode, payload[:2]) == (CLOSE, (1002).to_bytes(2, "big"))
        assert CLOSE_GRACE - 0.1 <= elapsed < CLOSE_GRACE + 1
        assert_connection_ends(websocket)


@pytest.mark.server_integration
def test_a_handler_that_sends_with_no_end_is_cut_off_at_the_grace_time(server):
    websocket, _conn = connect(server, "/ws/stream")
    with closing(websocket):
        start = time.monotonic()
        send_in_one_write(websocket, encode(TEXT, b"one"), encode(TEXT, b"two", rsv=0b100))
        ticks = 0
        while (frame := next_frame(websocket)) == (TEXT, b"tick"):
            ticks += 1
        elapsed = time.monotonic() - start
        assert ticks > 0
        assert (frame[0], frame[1][:2]) == (CLOSE, (1002).to_bytes(2, "big"))
        assert CLOSE_GRACE - 0.1 <= elapsed < CLOSE_GRACE + 1
        assert_connection_ends(websocket)


def oversized_frame_header(opcode: int) -> bytes:
    """The header of a masked frame of 1 TiB, with no payload."""
    return bytes([0x80 | opcode, 0x80 | 127]) + (1 << 40).to_bytes(8, "big") + b"mask"


@pytest.mark.server_integration
@pytest.mark.parametrize("opcode", [TEXT, BINARY, CONTINUATION])
def test_frame_over_the_limit_closes_with_1009_before_its_payload_arrives(server, opcode):
    """The server does not buffer the payload of a frame that its header puts over the limit."""
    websocket, conn = connect(server)
    send_in_one_write(websocket, oversized_frame_header(opcode), b"x" * 1000)
    assert_closed(server, websocket, conn, 1009)


@pytest.mark.server_integration
def test_frame_over_the_limit_with_a_header_in_small_writes_closes_with_1009(server):
    websocket, conn = connect(server)
    for byte in oversized_frame_header(BINARY):
        send_in_one_write(websocket, bytes([byte]))
        time.sleep(0.01)
    assert_closed(server, websocket, conn, 1009)


@pytest.mark.server_integration
def test_the_reply_to_a_message_goes_before_the_close_of_a_frame_over_the_limit(server):
    websocket, conn = connect(server)
    send_in_one_write(websocket, encode(TEXT, b"one"), oversized_frame_header(BINARY))
    assert next_frame(websocket) == (TEXT, b"one")
    assert_closed(server, websocket, conn, 1009)


@pytest.mark.server_integration
def test_a_handler_that_never_reads_gets_no_grace_time(server):
    """The handler got no message, so it has no reply to send. The close echo goes at once."""
    websocket, _conn = connect(server, "/ws/push")
    with closing(websocket):
        assert next_frame(websocket) == (TEXT, b"tick")
        start = time.monotonic()
        websocket._send_frame(CLOSE, (1000).to_bytes(2, "big"))
        while (frame := next_frame(websocket)) == (TEXT, b"tick"):
            pass
        assert frame == (CLOSE, (1000).to_bytes(2, "big"))
        assert time.monotonic() - start < CLOSE_GRACE / 2
        assert_connection_ends(websocket)


@pytest.mark.server_integration
def test_the_close_does_not_wait_for_the_work_of_the_handler_after_its_disconnect(server):
    """A handler that read the disconnect can send no more, so the close echo goes at once."""
    websocket, _conn = connect(server, "/ws/cleanup")
    with closing(websocket):
        websocket._send_frame(TEXT, b"one")
        assert next_frame(websocket) == (TEXT, b"one")
        start = time.monotonic()
        websocket._send_frame(CLOSE, (1000).to_bytes(2, "big"))
        assert next_frame(websocket) == (CLOSE, (1000).to_bytes(2, "big"))
        assert time.monotonic() - start < CLOSE_GRACE / 2
        assert_connection_ends(websocket)


@pytest.mark.server_integration
def test_heartbeat_timeout_sends_the_same_close_code_to_both_sides(make_server_project):
    """An idle client and its handler both get the going-away code."""
    project = make_server_project(api_module=app_module("ws_frames"))
    with project.start(env={"DJANGO_BOLT_WS_HEARTBEAT_INTERVAL": "1", "DJANGO_BOLT_WS_CLIENT_TIMEOUT": "0"}) as server:
        websocket, conn = connect(server)
        assert_closed(server, websocket, conn, 1001)


@pytest.mark.server_integration
@pytest.mark.parametrize("partial", [False, True])
def test_transport_eof_reports_abnormal_close_only_to_handler(server, partial):
    websocket, conn = connect(server)
    with closing(websocket._require_socket()) as sock:
        if partial:
            sock.sendall(encode(TEXT, b"cut short")[:-1])
        sock.shutdown(socket.SHUT_WR)
        assert_connection_ends(websocket)
    assert server.wait_for_json(f"/closes/{conn}", lambda _body: True) == {"code": 1006}
