"""Requests that must get the same answer from TestClient and from runbolt.

``test_testclient_production_parity.py`` sends each case through TestClient.
``test_testclient_parity_server_integration.py`` sends it to a real runbolt
server. Both check the same expectations, so a difference on either side fails.

``WEBSOCKET_CASES`` are WebSocket handshakes. ``WebSocketTestClient`` sends
them in ``tests/websockets/test_websocket_test_client_parity.py``.
``WEBSOCKET_MESSAGE_CASES`` are messages after the handshake, in the same files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2


@dataclass(frozen=True)
class ParityCase:
    id: str
    settings: dict[str, Any]
    method: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    # Files to make under the case directory, as relative path -> text.
    files: dict[str, str] = field(default_factory=dict)
    status: int = 200
    expect_headers: dict[str, str] = field(default_factory=dict)
    absent_headers: tuple[str, ...] = ()
    expect_json: Any = None

    def prepare(self, directory: Path) -> dict[str, Any]:
        """Make the files of the case. Return its settings, with "{dir}" filled in."""
        for relative, text in self.files.items():
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return {key: _fill(value, str(directory)) for key, value in self.settings.items()}

    def check(self, response: httpx2.Response) -> None:
        assert response.status_code == self.status, response.text
        for name, value in self.expect_headers.items():
            assert response.headers.get(name) == value, name
        for name in self.absent_headers:
            assert name not in response.headers, name
        if self.expect_json is not None:
            assert response.json() == self.expect_json


def _fill(value: Any, directory: str) -> Any:
    if isinstance(value, str):
        return value.replace("{dir}", directory)
    if isinstance(value, list):
        return [_fill(item, directory) for item in value]
    return value


PREFLIGHT = {"Origin": "https://a.example", "Access-Control-Request-Method": "GET"}

CASES = [
    ParityCase(
        # The server sends the UTF-8 bytes of the value, and httpx2 decodes them.
        id="a-utf8-header-value-reaches-the-client",
        settings={},
        method="GET",
        path="/utf8-header",
        expect_headers={"x-name": "日本"},
    ),
    ParityCase(
        id="upload-limit-defaults-to-one-megabyte",
        settings={},
        method="POST",
        path="/echo-len",
        body=b"x" * (2 * 1024 * 1024),
        status=413,
    ),
    ParityCase(
        id="max-header-size-applies",
        settings={"BOLT_MAX_HEADER_SIZE": 200},
        method="GET",
        path="/headers",
        headers={"X-Big": "y" * 300},
        status=431,
    ),
    ParityCase(
        id="max-header-size-applies-to-a-route-that-reads-no-header",
        settings={"BOLT_MAX_HEADER_SIZE": 200},
        method="GET",
        path="/plain",
        headers={"X-Big": "y" * 300},
        status=431,
    ),
    ParityCase(
        # Bolt has no header size limit of its own by default.
        id="a-9-kb-header-passes-by-default",
        settings={},
        method="GET",
        path="/plain",
        headers={"X-Big": "y" * 9000},
    ),
    ParityCase(
        # actix-http refuses a head of more than 96 headers. TestClient does too.
        id="more-than-96-headers-get-431",
        settings={},
        method="GET",
        path="/plain",
        headers={f"X-{index}": "1" for index in range(96)},
        status=431,
    ),
    ParityCase(
        id="cors-preflight-server-defaults",
        settings={"CORS_ALLOWED_ORIGINS": ["https://a.example"]},
        method="OPTIONS",
        path="/plain",
        headers=PREFLIGHT,
        status=204,
        expect_headers={
            "access-control-allow-origin": "https://a.example",
            "access-control-allow-headers": "Content-Type, Authorization",
            "access-control-max-age": "3600",
        },
    ),
    ParityCase(
        # With credentials, the preflight names the origin, not "*".
        id="cors-preflight-reads-each-setting",
        settings={
            "CORS_ALLOW_ALL_ORIGINS": True,
            "CORS_ALLOW_CREDENTIALS": True,
            "CORS_ALLOW_METHODS": ["GET", "POST"],
            "CORS_ALLOW_HEADERS": ["X-Custom", "Content-Type"],
            "CORS_EXPOSE_HEADERS": ["X-Total"],
            "CORS_PREFLIGHT_MAX_AGE": 600,
        },
        method="OPTIONS",
        path="/plain",
        headers=PREFLIGHT,
        status=204,
        expect_headers={
            "access-control-allow-origin": "https://a.example",
            "access-control-allow-credentials": "true",
            "access-control-allow-methods": "GET, POST",
            "access-control-allow-headers": "X-Custom, Content-Type",
            "access-control-expose-headers": "X-Total",
            "access-control-max-age": "600",
        },
    ),
    ParityCase(
        id="cors-origin-regexes-alone",
        settings={"CORS_ALLOWED_ORIGIN_REGEXES": [r"^https://.*\.example$"]},
        method="GET",
        path="/plain",
        headers={"Origin": "https://b.example"},
        expect_headers={"access-control-allow-origin": "https://b.example"},
    ),
    ParityCase(
        # Only CORS_ALLOW_ALL_ORIGINS allows every origin.
        id="cors-star-origin-is-not-a-wildcard",
        settings={"CORS_ALLOWED_ORIGINS": ["*"]},
        method="GET",
        path="/plain",
        headers={"Origin": "https://evil.test"},
        absent_headers=("access-control-allow-origin",),
    ),
    ParityCase(
        id="cors-empty-origins-unknown-route-preflight",
        settings={"CORS_ALLOWED_ORIGINS": []},
        method="OPTIONS",
        path="/nope",
        headers=PREFLIGHT,
        status=404,
    ),
    ParityCase(
        id="static-max-age-sets-cache-control",
        settings={"STATIC_URL": "/static/", "STATICFILES_DIRS": ["{dir}/static"], "BOLT_STATIC_MAX_AGE": 60},
        files={"static/app.css": "body {}\n"},
        method="GET",
        path="/static/app.css",
        expect_headers={"cache-control": "public, max-age=60"},
    ),
    ParityCase(
        id="static-scope-matches-at-a-segment-boundary",
        settings={"STATIC_URL": "/static/", "STATICFILES_DIRS": ["{dir}/static"]},
        files={"static/app.css": "body {}\n", "static/x/app.css": "body {}\n"},
        method="GET",
        path="/staticx/app.css",
        status=404,
    ),
    ParityCase(
        id="media-files-are-served",
        settings={"MEDIA_URL": "/media/", "MEDIA_ROOT": "{dir}/media", "BOLT_MEDIA_MAX_AGE": 30},
        files={"media/a.txt": "hello\n"},
        method="GET",
        path="/media/a.txt",
        expect_headers={"cache-control": "private, max-age=30"},
    ),
    ParityCase(
        id="trusted-proxy-forwards-the-client-address",
        settings={"BOLT_TRUSTED_PROXIES": ["127.0.0.1"]},
        method="GET",
        path="/remote",
        headers={"X-Forwarded-For": "203.0.113.9"},
        expect_json={"remote": "203.0.113.9"},
    ),
    ParityCase(
        id="untrusted-peer-is-the-client-address",
        settings={},
        method="GET",
        path="/remote",
        headers={"X-Forwarded-For": "203.0.113.9"},
        expect_json={"remote": "127.0.0.1"},
    ),
]


@dataclass(frozen=True)
class WebSocketParityCase:
    """A WebSocket handshake and its status: 101 when the server accepts it."""

    id: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    status: int = 101


# The checks that the server runs on each request head before routing.
WEBSOCKET_CASES = [
    WebSocketParityCase(id="ws-handshake-is-accepted", path="/ws"),
    WebSocketParityCase(id="ws-path-with-no-route-gets-404", path="/nowhere", status=404),
    WebSocketParityCase(id="ws-invalid-host-gets-400", path="/ws", headers={"Host": "user@a.example"}, status=400),
    WebSocketParityCase(
        id="ws-max-header-size-applies",
        path="/ws",
        headers={"X-Big": "y" * 300},
        settings={"BOLT_MAX_HEADER_SIZE": 200},
        status=431,
    ),
    WebSocketParityCase(id="ws-a-9-kb-header-passes-by-default", path="/ws", headers={"X-Big": "y" * 9000}),
    WebSocketParityCase(
        id="ws-more-than-96-headers-get-431",
        path="/ws",
        headers={f"X-{index}": "1" for index in range(100)},
        status=431,
    ),
    WebSocketParityCase(
        id="ws-target-that-names-another-host-gets-400",
        path="http://b.example/ws",
        headers={"Host": "a.example"},
        status=400,
    ),
    WebSocketParityCase(
        id="ws-target-with-userinfo-gets-400",
        path="http://user@a.example/ws",
        headers={"Host": "a.example"},
        status=400,
    ),
    WebSocketParityCase(
        id="ws-target-that-names-the-host-passes", path="http://a.example/ws", headers={"Host": "a.example"}
    ),
    # DJANGO_BOLT_MAX_PARAM_LENGTH (8192 bytes) checks each declared header and cookie, also a string.
    WebSocketParityCase(
        id="ws-declared-string-header-over-max-param-length-gets-400",
        path="/ws/declared",
        headers={"X-Tag": "x" * 8193},
        status=400,
    ),
    WebSocketParityCase(
        id="ws-declared-string-cookie-over-max-param-length-gets-400",
        path="/ws/declared",
        headers={"Cookie": f"session={'x' * 8193}"},
        status=400,
    ),
    # A name can occur two times. The last value counts, as in HTTP and in Django.
    WebSocketParityCase(
        id="ws-repeated-cookie-name-checks-the-last-value-only",
        path="/ws/declared",
        headers={"Cookie": f"session={'x' * 8193}; session=ok"},
    ),
    WebSocketParityCase(
        id="ws-undeclared-header-over-max-param-length-passes",
        path="/ws/declared",
        headers={"X-Big": "x" * 9000, "Cookie": f"big={'x' * 9000}"},
    ),
]


# The settings of the message cases. The limit is small, so a case sends little data.
WEBSOCKET_MESSAGE_LIMIT = 64
WEBSOCKET_MESSAGE_SETTINGS = {"BOLT_WS_MAX_MESSAGE_SIZE": WEBSOCKET_MESSAGE_LIMIT}


@dataclass(frozen=True)
class WebSocketMessageParityCase:
    """Messages to ``/ws/echo`` with ``WEBSOCKET_MESSAGE_SETTINGS``, and their result.

    The client gets ``echoes``. When ``close_code`` is set, the client then gets
    a close frame with that code, and the handler gets ``WebSocketDisconnect``
    with the same code.
    """

    id: str
    messages: tuple[str | bytes, ...]
    echoes: tuple[str | bytes, ...]
    close_code: int | None = None


WEBSOCKET_MESSAGE_CASES = [
    WebSocketMessageParityCase(
        id="ws-text-of-the-limit-is-echoed",
        messages=("x" * WEBSOCKET_MESSAGE_LIMIT,),
        echoes=("x" * WEBSOCKET_MESSAGE_LIMIT,),
    ),
    WebSocketMessageParityCase(
        id="ws-text-one-byte-over-the-limit-closes-with-1009",
        messages=("x" * (WEBSOCKET_MESSAGE_LIMIT + 1),),
        echoes=(),
        close_code=1009,
    ),
    # The limit counts the bytes of UTF-8, as on the wire. "é" is 2 bytes.
    WebSocketMessageParityCase(
        id="ws-text-of-the-limit-in-utf8-bytes-is-echoed",
        messages=("é" * (WEBSOCKET_MESSAGE_LIMIT // 2),),
        echoes=("é" * (WEBSOCKET_MESSAGE_LIMIT // 2),),
    ),
    WebSocketMessageParityCase(
        id="ws-text-one-utf8-byte-over-the-limit-closes-with-1009",
        messages=("é" * (WEBSOCKET_MESSAGE_LIMIT // 2) + "a",),
        echoes=(),
        close_code=1009,
    ),
    WebSocketMessageParityCase(
        id="ws-bytes-of-the-limit-are-echoed",
        messages=(b"x" * WEBSOCKET_MESSAGE_LIMIT,),
        echoes=(b"x" * WEBSOCKET_MESSAGE_LIMIT,),
    ),
    WebSocketMessageParityCase(
        id="ws-bytes-one-byte-over-the-limit-close-with-1009",
        messages=(b"x" * (WEBSOCKET_MESSAGE_LIMIT + 1),),
        echoes=(),
        close_code=1009,
    ),
    WebSocketMessageParityCase(
        id="ws-the-echo-of-an-earlier-message-comes-before-the-close",
        messages=("hi", "x" * (WEBSOCKET_MESSAGE_LIMIT + 1)),
        echoes=("hi",),
        close_code=1009,
    ),
]
