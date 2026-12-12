"""runbolt answers each parity case as TestClient does.

``test_testclient_production_parity.py`` sends the same cases through
TestClient. If runbolt changes how it reads a setting, this file fails.
"""

from __future__ import annotations

import pytest

from .apps import app_module
from .helpers import SimpleWebSocketClient, attempt_ws_upgrade, create_server_project
from .parity_cases import (
    CASES,
    WEBSOCKET_CASES,
    WEBSOCKET_MESSAGE_CASES,
    WEBSOCKET_MESSAGE_SETTINGS,
    ParityCase,
    WebSocketMessageParityCase,
    WebSocketParityCase,
)

TEXT, BINARY, CLOSE, PING = 0x1, 0x2, 0x8, 0x9


@pytest.mark.server_integration
@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_runbolt_answers_as_testclient(case: ParityCase, make_server_project, tmp_path):
    settings = case.prepare(tmp_path)
    settings_extra = "\n".join(f"{name} = {value!r}" for name, value in settings.items())
    project = make_server_project(api_module=app_module("testclient_parity"), settings_extra=settings_extra)
    with project.start() as server:
        case.check(server.request(case.method, case.path, headers=case.headers, content=case.body))


@pytest.mark.server_integration
@pytest.mark.parametrize("case", WEBSOCKET_CASES, ids=[case.id for case in WEBSOCKET_CASES])
def test_runbolt_answers_a_handshake_as_the_websocket_test_client(case: WebSocketParityCase, make_server_project):
    settings_extra = "\n".join(f"{name} = {value!r}" for name, value in case.settings.items())
    project = make_server_project(api_module=app_module("testclient_parity"), settings_extra=settings_extra)
    with project.start() as server:
        status_line, _body = attempt_ws_upgrade(server.host, server.port, case.path, headers=case.headers)
    assert status_line.split(" ")[1] == str(case.status), status_line


@pytest.fixture(scope="module")
def message_server(tmp_path_factory):
    settings_extra = "\n".join(f"{name} = {value!r}" for name, value in WEBSOCKET_MESSAGE_SETTINGS.items())
    project = create_server_project(
        tmp_path_factory.mktemp("ws_message_parity"),
        api_module=app_module("testclient_parity"),
        settings_extra=settings_extra,
    )
    with project.start() as server:
        yield server


def _next_frame(websocket: SimpleWebSocketClient) -> tuple[int, bytes]:
    """The next frame that is not a heartbeat ping of the server."""
    while True:
        opcode, payload = websocket._receive_frame()
        if opcode != PING:
            return opcode, payload


@pytest.mark.server_integration
@pytest.mark.parametrize("case", WEBSOCKET_MESSAGE_CASES, ids=[case.id for case in WEBSOCKET_MESSAGE_CASES])
def test_runbolt_applies_the_message_limit_as_the_websocket_test_client(
    case: WebSocketMessageParityCase, message_server
):
    conn = case.id
    websocket = SimpleWebSocketClient(message_server.host, message_server.port, f"/ws/echo?conn={conn}")
    websocket.connect()
    try:
        for message in case.messages:
            if isinstance(message, str):
                websocket.send_text(message)
            else:
                websocket.send_bytes(message)
        echoes = []
        for _ in case.echoes:
            opcode, payload = _next_frame(websocket)
            assert opcode in (TEXT, BINARY)
            echoes.append(payload.decode() if opcode == TEXT else payload)
        assert tuple(echoes) == case.echoes
        if case.close_code is not None:
            opcode, payload = _next_frame(websocket)
            assert opcode == CLOSE
            assert int.from_bytes(payload[:2], "big") == case.close_code
    finally:
        websocket.close()
    if case.close_code is not None:
        closes = message_server.wait_for_json(f"/ws/closes/{conn}", lambda _body: True)
        assert closes == {"code": case.close_code}
