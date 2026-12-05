"""
WebSocket tests using WebSocketTestClient.

Tests the WebSocket functionality including:
- Echo (text, json, binary)
- Path parameters with type coercion
- Query parameters (via Query() marker)
- Headers (via Header() marker)
- Cookies (via Cookie() marker)
- Close handling
- Guards/auth integration with real JWT tokens
- Error handling
"""

from __future__ import annotations

import contextlib
import functools
import re
import time
from typing import Annotated

import jwt
import pytest

from django_bolt import BoltAPI, WebSocket
from django_bolt.auth import IsAuthenticated, JWTAuthentication, Requires
from django_bolt.param_functions import Cookie, Header, Query
from django_bolt.testing import ConnectionClosed, HandshakeRejected, TestClient, WebSocketTestClient
from django_bolt.websocket import CloseCode

# Test secret for JWT tokens
TEST_JWT_SECRET = "test-secret-key-for-websocket-tests"


def create_test_jwt(
    user_id: int = 123,
    is_staff: bool = False,
    is_superuser: bool = False,
    permissions: list[str] | None = None,
) -> str:
    """Create a JWT token for testing."""
    payload = {
        "sub": str(user_id),
        "user_id": str(user_id),
        "is_staff": is_staff,
        "is_superuser": is_superuser,
        "permissions": permissions or [],
        "exp": int(time.time()) + 3600,  # 1 hour from now
        "iat": int(time.time()),
    }
    return jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")


@pytest.fixture
def api():
    """Create test API with WebSocket routes."""
    api = BoltAPI()

    # Echo handler
    @api.websocket("/ws/echo")
    async def echo_handler(websocket: WebSocket):
        await websocket.accept()
        with contextlib.suppress(Exception):
            async for message in websocket.iter_text():
                await websocket.send_text(f"Echo: {message}")

    # JSON handler
    @api.websocket("/ws/json")
    async def json_handler(websocket: WebSocket):
        await websocket.accept()
        with contextlib.suppress(Exception):
            async for data in websocket.iter_json():
                response = {
                    "received": data,
                    "type": type(data).__name__,
                }
                await websocket.send_json(response)

    # Binary handler
    @api.websocket("/ws/binary")
    async def binary_handler(websocket: WebSocket):
        await websocket.accept()
        with contextlib.suppress(Exception):
            async for data in websocket.iter_bytes():
                # Echo back with length prefix
                await websocket.send_bytes(len(data).to_bytes(4, "big") + data)

    # Path params handler
    @api.websocket("/ws/chat/{room_id}")
    async def chat_handler(websocket: WebSocket, room_id: str):
        await websocket.accept()
        await websocket.send_text(f"Joined room: {room_id}")
        with contextlib.suppress(Exception):
            async for message in websocket.iter_text():
                await websocket.send_text(f"[{room_id}] {message}")

    # Multiple path params
    @api.websocket("/ws/user/{user_id}/channel/{channel_id}")
    async def multi_param_handler(websocket: WebSocket, user_id: str, channel_id: str):
        await websocket.accept()
        await websocket.send_json(
            {
                "user_id": user_id,
                "channel_id": channel_id,
                "status": "connected",
            }
        )

    # Query params handler
    @api.websocket("/ws/auth")
    async def auth_query_handler(websocket: WebSocket):
        await websocket.accept()
        token = websocket.query_params.get("token", "none")
        await websocket.send_json({"authenticated": token != "none", "token": token})

    # Headers handler
    @api.websocket("/ws/headers")
    async def headers_handler(websocket: WebSocket):
        await websocket.accept()
        user_agent = websocket.headers.get("user-agent", "unknown")
        custom = websocket.headers.get("x-custom-header", "none")
        await websocket.send_json(
            {
                "user_agent": user_agent,
                "custom_header": custom,
            }
        )

    # Close handlers
    @api.websocket("/ws/close-normal")
    async def close_normal_handler(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close(code=CloseCode.NORMAL, reason="done")

    @api.websocket("/ws/close-error")
    async def close_error_handler(websocket: WebSocket):
        await websocket.accept()
        await websocket.close(code=CloseCode.INTERNAL_ERROR, reason="something went wrong")

    # Type coercion handlers
    @api.websocket("/ws/typed/user/{user_id}")
    async def user_handler(websocket: WebSocket, user_id: int):
        await websocket.accept()
        await websocket.send_json(
            {
                "user_id": user_id,
                "type": type(user_id).__name__,
            }
        )

    @api.websocket("/ws/typed/price/{price}")
    async def price_handler(websocket: WebSocket, price: float):
        await websocket.accept()
        await websocket.send_json(
            {
                "price": price,
                "type": type(price).__name__,
            }
        )

    @api.websocket("/ws/typed/active/{active}")
    async def active_handler(websocket: WebSocket, active: bool):
        await websocket.accept()
        await websocket.send_json(
            {
                "active": active,
                "type": type(active).__name__,
            }
        )

    # Guard-protected handlers with real JWT authentication
    @api.websocket("/ws/public")
    async def public_ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("public")

    @api.websocket(
        "/ws/protected",
        auth=[JWTAuthentication(secret=TEST_JWT_SECRET)],
        guards=[IsAuthenticated()],
    )
    async def protected_ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("protected")

    @api.websocket(
        "/ws/admin",
        auth=[JWTAuthentication(secret=TEST_JWT_SECRET)],
        guards=[Requires("is_superuser", True)],
    )
    async def admin_ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("admin")

    @api.websocket(
        "/ws/permission",
        auth=[JWTAuthentication(secret=TEST_JWT_SECRET)],
        guards=[Requires("permissions", "api.view_data")],
    )
    async def permission_ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("has permission")

    # Error handler
    @api.websocket("/ws/error")
    async def error_handler(websocket: WebSocket):
        await websocket.accept()
        raise ValueError("Test error")

    # Slow handler for timeout test
    @api.websocket("/ws/slow")
    async def slow_handler(websocket: WebSocket):
        await websocket.accept()
        # Send nothing and stay connected, so the client times out.
        # A return here closes the connection with 1000.
        async for _message in websocket.iter_text():
            pass

    return api


# --- Echo Tests ---


@pytest.mark.asyncio
async def test_websocket_echo_text(api):
    """Test basic text echo."""
    async with WebSocketTestClient(api, "/ws/echo") as ws:
        await ws.send_text("hello")
        response = await ws.receive_text()
        assert response == "Echo: hello"


@pytest.mark.asyncio
async def test_websocket_echo_multiple(api):
    """Test multiple messages in sequence."""
    async with WebSocketTestClient(api, "/ws/echo") as ws:
        for i in range(3):
            await ws.send_text(f"message {i}")
            response = await ws.receive_text()
            assert response == f"Echo: message {i}"


@pytest.mark.asyncio
async def test_websocket_echo_unicode(api):
    """Test echoing unicode characters."""
    async with WebSocketTestClient(api, "/ws/echo") as ws:
        await ws.send_text("Hello 世界")
        response = await ws.receive_text()
        assert response == "Echo: Hello 世界"


# --- JSON Tests ---


@pytest.mark.asyncio
async def test_websocket_json_dict(api):
    """Test sending and receiving JSON dict."""
    async with WebSocketTestClient(api, "/ws/json") as ws:
        await ws.send_json({"name": "test", "value": 42})
        response = await ws.receive_json()
        assert response["received"] == {"name": "test", "value": 42}
        assert response["type"] == "dict"


@pytest.mark.asyncio
async def test_websocket_json_list(api):
    """Test sending and receiving JSON list."""
    async with WebSocketTestClient(api, "/ws/json") as ws:
        await ws.send_json([1, 2, 3, "four"])
        response = await ws.receive_json()
        assert response["received"] == [1, 2, 3, "four"]
        assert response["type"] == "list"


# --- Binary Tests ---


@pytest.mark.asyncio
async def test_websocket_binary(api):
    """Test binary message echo."""
    async with WebSocketTestClient(api, "/ws/binary") as ws:
        data = b"\x00\x01\x02\x03\x04"
        await ws.send_bytes(data)
        response = await ws.receive_bytes()
        length = int.from_bytes(response[:4], "big")
        assert length == len(data)
        assert response[4:] == data


@pytest.mark.asyncio
async def test_websocket_route_has_the_api_prefix_and_documents_its_auth():
    """A WebSocket route gets the prefix of the API. An explicit ``auth`` shows as the security of its operation."""
    api = BoltAPI(prefix="/api")

    @api.websocket("/ws/open")
    async def open_route(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("open")

    @api.websocket("/ws/private", auth=[JWTAuthentication(secret=TEST_JWT_SECRET)], guards=[IsAuthenticated()])
    async def private_route(websocket: WebSocket):
        await websocket.accept()

    async with WebSocketTestClient(api, "/api/ws/open") as ws:
        assert await ws.receive_text() == "open"

    with pytest.raises(HandshakeRejected) as rejected:
        async with WebSocketTestClient(api, "/ws/open"):
            pass
    assert rejected.value.status_code == 404

    api._register_openapi_routes()
    with TestClient(api) as client:
        paths = client.get("/docs/openapi.json").json()["paths"]

    assert "security" not in paths["/api/ws/open"]["get"]
    assert paths["/api/ws/private"]["get"]["security"] == [{"BearerAuth": []}]


# --- Path Parameter Tests ---


@pytest.mark.asyncio
async def test_websocket_path_param(api):
    """Test WebSocket with path parameter."""
    async with WebSocketTestClient(api, "/ws/chat/general") as ws:
        welcome = await ws.receive_text()
        assert welcome == "Joined room: general"

        await ws.send_text("hello everyone")
        response = await ws.receive_text()
        assert response == "[general] hello everyone"


@pytest.mark.asyncio
async def test_websocket_multiple_path_params(api):
    """Test WebSocket with multiple path parameters."""
    async with WebSocketTestClient(api, "/ws/user/42/channel/tech") as ws:
        response = await ws.receive_json()
        assert response == {
            "user_id": "42",
            "channel_id": "tech",
            "status": "connected",
        }


@pytest.mark.asyncio
async def test_websocket_path_param_is_url_decoded(api):
    """Test a path value is URL-decoded, as for an HTTP route."""
    async with WebSocketTestClient(api, "/ws/chat/hello%20world") as ws:
        welcome = await ws.receive_text()
        assert welcome == "Joined room: hello world"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "url", "expected"),
    [
        ("/ws/ü", "/ws/%C3%BC", "/ws/ü"),
        ("/ws/a b", "/ws/a%20b", "/ws/a b"),
        ("/ws/ü b/{room}", "/ws/%C3%BC%20b/x%20y", "/ws/ü b/x y"),
        # A path that has the escapes already keeps them.
        ("/ws/%C3%A9", "/ws/%C3%A9", "/ws/%C3%A9"),
        # Each form of an escape matches, as for an HTTP route.
        ("/ws/ü", "/ws/%c3%bc", "/ws/ü"),
        ("/ws/ü b/{room}", "/ws/%c3%Bc%20b/x%2fy", "/ws/ü b/x/y"),
        ("/ws/a:b", "/ws/%61%3ab", "/ws/a:b"),
        ("/ws/%c3%a9", "/ws/%C3%A9", "/ws/%c3%a9"),
    ],
)
async def test_websocket_route_path_with_a_character_that_a_url_escapes_matches(route, url, expected):
    """A client sends such a character as a percent escape, and the route accepts."""
    escape_api = BoltAPI()

    if "{room}" in route:

        @escape_api.websocket(route)
        async def handler(websocket: WebSocket, room: str):
            await websocket.accept()
            await websocket.send_text(route.replace("{room}", room))

    else:

        @escape_api.websocket(route)
        async def handler(websocket: WebSocket):
            await websocket.accept()
            await websocket.send_text(route)

    async with WebSocketTestClient(escape_api, url) as ws:
        assert await ws.receive_text() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("trailing_slash", ["strip", "append", "keep"])
@pytest.mark.parametrize("mounted", [False, True])
@pytest.mark.parametrize("route_path", ["/ws/room", "/ws/room/", "/ws/{name}", "/ws/{name}/"])
async def test_websocket_route_with_trailing_slash_is_reachable(trailing_slash, mounted, route_path):
    """Test a WebSocket route answers with and without a trailing slash, for each mode of the API.

    The server test for the same rule is
    integration/test_websocket_trailing_slash_server_integration.py.
    """
    api = BoltAPI(trailing_slash=trailing_slash)

    if "{name}" in route_path:

        @api.websocket(route_path)
        async def named_room(websocket: WebSocket, name: str):
            await websocket.accept()
            await websocket.send_text("joined" if name == "room" else name)

    else:

        @api.websocket(route_path)
        async def room(websocket: WebSocket):
            await websocket.accept()
            await websocket.send_text("joined")

    prefix = ""
    if mounted:
        parent = BoltAPI(trailing_slash=trailing_slash)
        parent.mount("/chat", api)
        api, prefix = parent, "/chat"

    for url in (f"{prefix}/ws/room", f"{prefix}/ws/room/"):
        async with WebSocketTestClient(api, url) as ws:
            assert await ws.receive_text() == "joined"


# --- Query Parameter Tests ---


@pytest.mark.asyncio
async def test_websocket_query_param(api):
    """Test accessing query parameters."""
    async with WebSocketTestClient(api, "/ws/auth", query_string="token=secret123") as ws:
        response = await ws.receive_json()
        assert response["authenticated"] is True
        assert response["token"] == "secret123"


@pytest.mark.asyncio
async def test_websocket_no_query_param(api):
    """Test without query parameters."""
    async with WebSocketTestClient(api, "/ws/auth") as ws:
        response = await ws.receive_json()
        assert response["authenticated"] is False
        assert response["token"] == "none"


# --- Header Tests ---


@pytest.mark.asyncio
async def test_websocket_headers(api):
    """Test accessing custom headers."""
    headers = {
        "User-Agent": "TestClient/1.0",
        "X-Custom-Header": "custom-value",
    }
    async with WebSocketTestClient(api, "/ws/headers", headers=headers) as ws:
        response = await ws.receive_json()
        assert response["user_agent"] == "TestClient/1.0"
        assert response["custom_header"] == "custom-value"


# --- Close Tests ---


@pytest.mark.asyncio
async def test_websocket_server_close_normal(api):
    """Test server-initiated normal close."""
    async with WebSocketTestClient(api, "/ws/close-normal") as ws:
        msg = await ws.receive_text()
        assert msg == "hello"

        with pytest.raises(ConnectionClosed) as exc_info:
            await ws.receive_text()

        assert exc_info.value.code == CloseCode.NORMAL
        assert exc_info.value.reason == "done"


@pytest.mark.asyncio
async def test_websocket_server_close_error(api):
    """Test server-initiated error close."""
    async with WebSocketTestClient(api, "/ws/close-error") as ws:
        with pytest.raises(ConnectionClosed) as exc_info:
            await ws.receive_text()

        assert exc_info.value.code == CloseCode.INTERNAL_ERROR
        assert exc_info.value.reason == "something went wrong"


@pytest.mark.asyncio
async def test_websocket_server_close_reason_reaches_receive_bytes(api):
    """The close reason of the handler is in the error of each receive method."""
    async with WebSocketTestClient(api, "/ws/close-error") as ws:
        with pytest.raises(ConnectionClosed) as exc_info:
            await ws.receive_bytes()

        assert exc_info.value.code == CloseCode.INTERNAL_ERROR
        assert exc_info.value.reason == "something went wrong"


@pytest.mark.asyncio
async def test_websocket_handler_error_closes_with_the_reason_of_the_server(api):
    """The server closes with 1011 and the reason "Internal error" when the handler raises after accept."""
    with pytest.raises(ValueError, match="Test error"):
        async with WebSocketTestClient(api, "/ws/error") as ws:
            with pytest.raises(ConnectionClosed) as exc_info:
                await ws.receive_text()

            assert exc_info.value.code == CloseCode.INTERNAL_ERROR
            assert exc_info.value.reason == "Internal error"


# --- Type Coercion Tests ---


@pytest.mark.asyncio
async def test_websocket_int_coercion(api):
    """Test integer path parameter coercion."""
    async with WebSocketTestClient(api, "/ws/typed/user/42") as ws:
        response = await ws.receive_json()
        assert response["user_id"] == 42
        assert response["type"] == "int"


@pytest.mark.asyncio
async def test_websocket_float_coercion(api):
    """Test float path parameter coercion."""
    async with WebSocketTestClient(api, "/ws/typed/price/19.99") as ws:
        response = await ws.receive_json()
        assert response["price"] == 19.99
        assert response["type"] == "float"


@pytest.mark.asyncio
async def test_websocket_bool_coercion(api):
    """Test bool path parameter coercion."""
    async with WebSocketTestClient(api, "/ws/typed/active/true") as ws:
        response = await ws.receive_json()
        assert response["active"] is True
        assert response["type"] == "bool"

    async with WebSocketTestClient(api, "/ws/typed/active/false") as ws:
        response = await ws.receive_json()
        assert response["active"] is False
        assert response["type"] == "bool"


# --- Guard Tests ---


@pytest.mark.asyncio
async def test_websocket_public_route(api):
    """Test public route works without auth."""
    async with WebSocketTestClient(api, "/ws/public") as ws:
        msg = await ws.receive_text()
        assert msg == "public"


@pytest.mark.asyncio
async def test_websocket_protected_without_auth(api):
    """Test protected route fails without auth context."""
    with pytest.raises(PermissionError) as exc_info:
        async with WebSocketTestClient(api, "/ws/protected"):
            pass

    assert "Authentication required" in str(exc_info.value)


@pytest.mark.asyncio
async def test_websocket_protected_with_auth(api):
    """Test protected route works with valid JWT token."""
    # Create a valid JWT token
    token = create_test_jwt(user_id=123)
    headers = {"Authorization": f"Bearer {token}"}

    async with WebSocketTestClient(api, "/ws/protected", headers=headers) as ws:
        msg = await ws.receive_text()
        assert msg == "protected"


@pytest.mark.asyncio
async def test_websocket_admin_route(api):
    """Test admin route requires superuser."""
    # Regular user token (not superuser)
    regular_token = create_test_jwt(user_id=123, is_superuser=False)
    regular_headers = {"Authorization": f"Bearer {regular_token}"}

    # Regular user should fail
    with pytest.raises(PermissionError) as exc_info:
        async with WebSocketTestClient(api, "/ws/admin", headers=regular_headers):
            pass
    assert "Permission denied" in str(exc_info.value)

    # Admin token (superuser)
    admin_token = create_test_jwt(user_id=123, is_superuser=True, is_staff=True)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # Admin should succeed
    async with WebSocketTestClient(api, "/ws/admin", headers=admin_headers) as ws:
        msg = await ws.receive_text()
        assert msg == "admin"


@pytest.mark.asyncio
async def test_websocket_permission_route(api):
    """Test permission-guarded route."""
    # User without permission
    no_perm_token = create_test_jwt(user_id=123, permissions=[])
    no_perm_headers = {"Authorization": f"Bearer {no_perm_token}"}

    # Without permission should fail
    with pytest.raises(PermissionError) as exc_info:
        async with WebSocketTestClient(api, "/ws/permission", headers=no_perm_headers):
            pass
    assert "Permission denied" in str(exc_info.value)

    # User with permission
    with_perm_token = create_test_jwt(user_id=123, permissions=["api.view_data"])
    with_perm_headers = {"Authorization": f"Bearer {with_perm_token}"}

    # With permission should succeed
    async with WebSocketTestClient(api, "/ws/permission", headers=with_perm_headers) as ws:
        msg = await ws.receive_text()
        assert msg == "has permission"


# --- Error Handling Tests ---


@pytest.mark.asyncio
async def test_websocket_handler_error(api):
    """Test handler error handling."""
    with pytest.raises(ValueError) as exc_info:
        async with WebSocketTestClient(api, "/ws/error"):
            pass

    assert "Test error" in str(exc_info.value)


@pytest.mark.asyncio
async def test_websocket_receive_timeout(api):
    """Test receive timeout."""
    async with WebSocketTestClient(api, "/ws/slow") as ws:
        with pytest.raises(TimeoutError):
            await ws.receive_text(timeout=0.1)


# --- State Tests ---


@pytest.mark.asyncio
async def test_websocket_connection_state(api):
    """Test connection state tracking."""
    ws = WebSocketTestClient(api, "/ws/echo")
    assert ws.closed is False

    async with ws:
        await ws.send_text("test")
        await ws.receive_text()
        assert ws.accepted is True
        assert ws.closed is False

    assert ws.closed is True


# --- Parameter Injection Tests ---
# These tests verify that the production injector code path works correctly.
# They use Query(), Header(), and Cookie() markers which require the
# pre-compiled injector (not manual parameter extraction).


@pytest.fixture
def injection_api():
    """Create test API with parameter injection WebSocket routes."""
    api = BoltAPI()

    # Query parameter injection via Query() marker
    @api.websocket("/ws/inject/query")
    async def query_inject_handler(
        websocket: WebSocket,
        token: Annotated[str, Query()],
        limit: Annotated[int, Query()] = 10,
    ):
        await websocket.accept()
        await websocket.send_json(
            {
                "token": token,
                "token_type": type(token).__name__,
                "limit": limit,
                "limit_type": type(limit).__name__,
            }
        )

    # Header injection via Header() marker
    @api.websocket("/ws/inject/header")
    async def header_inject_handler(
        websocket: WebSocket,
        authorization: Annotated[str, Header()],
        x_request_id: Annotated[str, Header(alias="x-request-id")] = "default",
    ):
        await websocket.accept()
        await websocket.send_json(
            {
                "authorization": authorization,
                "x_request_id": x_request_id,
            }
        )

    # Cookie injection via Cookie() marker
    @api.websocket("/ws/inject/cookie")
    async def cookie_inject_handler(
        websocket: WebSocket,
        session_id: Annotated[str, Cookie(alias="session")],
        theme: Annotated[str, Cookie()] = "light",
    ):
        await websocket.accept()
        await websocket.send_json(
            {
                "session_id": session_id,
                "theme": theme,
            }
        )

    # Typed header and cookie values are converted in Rust, as in HTTP.
    @api.websocket("/ws/inject/typed")
    async def typed_header_cookie_handler(
        websocket: WebSocket,
        x_count: Annotated[int, Header()],
        page: Annotated[int, Cookie()] = 1,
    ):
        await websocket.accept()
        await websocket.send_json(
            {
                "x_count": x_count,
                "x_count_type": type(x_count).__name__,
                "page": page,
                "page_type": type(page).__name__,
            }
        )

    # Mixed injection (path + query + header + cookie)
    @api.websocket("/ws/inject/mixed/{room_id}")
    async def mixed_inject_handler(
        websocket: WebSocket,
        room_id: int,  # Path param with type coercion
        token: Annotated[str, Query()],
        authorization: Annotated[str, Header()],
        session: Annotated[str, Cookie(alias="session")],
    ):
        await websocket.accept()
        await websocket.send_json(
            {
                "room_id": room_id,
                "room_id_type": type(room_id).__name__,
                "token": token,
                "authorization": authorization,
                "session": session,
            }
        )

    return api


@pytest.mark.asyncio
async def test_websocket_query_injection(injection_api):
    """Test Query() parameter injection works via production injector."""
    async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=abc123&limit=50") as ws:
        response = await ws.receive_json()
        assert response["token"] == "abc123"
        assert response["token_type"] == "str"
        assert response["limit"] == 50
        assert response["limit_type"] == "int"


@pytest.mark.asyncio
async def test_websocket_query_plus_decodes_to_space(injection_api):
    """A `+` in the query is a space and `%2B` is a literal `+`, as in Django."""
    async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=hello+world%2B1") as ws:
        response = await ws.receive_json()
        assert response["token"] == "hello world+1"


@pytest.mark.asyncio
async def test_websocket_query_key_without_value_is_empty(injection_api):
    """A query key with no `=` has an empty value, as in HTTP routes and Django."""
    async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token") as ws:
        response = await ws.receive_json()
        assert response["token"] == ""


@pytest.mark.asyncio
async def test_websocket_query_replaces_bytes_that_are_not_utf8(injection_api):
    """Bytes that are not UTF-8 become U+FFFD, as in HTTP routes and Django."""
    async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=a+%FF") as ws:
        response = await ws.receive_json()
        assert response["token"] == "a \ufffd"


@pytest.mark.asyncio
async def test_websocket_query_injection_default(injection_api):
    """Test Query() parameter uses default value when not provided."""
    async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=xyz") as ws:
        response = await ws.receive_json()
        assert response["token"] == "xyz"
        assert response["limit"] == 10  # Default value


@pytest.mark.asyncio
async def test_websocket_header_injection(injection_api):
    """Test Header() parameter injection works via production injector."""
    headers = {
        "Authorization": "Bearer secret-token",
        "X-Request-ID": "req-12345",
    }
    async with WebSocketTestClient(injection_api, "/ws/inject/header", headers=headers) as ws:
        response = await ws.receive_json()
        assert response["authorization"] == "Bearer secret-token"
        assert response["x_request_id"] == "req-12345"


@pytest.mark.asyncio
async def test_websocket_header_injection_default(injection_api):
    """Test Header() parameter uses default value when not provided."""
    headers = {
        "Authorization": "Bearer token",
    }
    async with WebSocketTestClient(injection_api, "/ws/inject/header", headers=headers) as ws:
        response = await ws.receive_json()
        assert response["authorization"] == "Bearer token"
        assert response["x_request_id"] == "default"


@pytest.mark.asyncio
async def test_websocket_cookie_injection(injection_api):
    """Test Cookie() parameter injection works via production injector."""
    headers = {
        "Cookie": "session=sess-abc123; theme=dark",
    }
    async with WebSocketTestClient(injection_api, "/ws/inject/cookie", headers=headers) as ws:
        response = await ws.receive_json()
        assert response["session_id"] == "sess-abc123"
        assert response["theme"] == "dark"


@pytest.mark.asyncio
async def test_websocket_cookie_injection_default(injection_api):
    """Test Cookie() parameter uses default value when not provided."""
    headers = {
        "Cookie": "session=my-session",
    }
    async with WebSocketTestClient(injection_api, "/ws/inject/cookie", headers=headers) as ws:
        response = await ws.receive_json()
        assert response["session_id"] == "my-session"
        assert response["theme"] == "light"  # Default value


@pytest.mark.asyncio
async def test_websocket_typed_header_and_cookie(injection_api):
    """Test typed Header() and Cookie() values arrive as their declared types."""
    headers = {"X-Count": "5", "Cookie": "page=3"}
    async with WebSocketTestClient(injection_api, "/ws/inject/typed", headers=headers) as ws:
        response = await ws.receive_json()
        assert response == {"x_count": 5, "x_count_type": "int", "page": 3, "page_type": "int"}


@pytest.mark.asyncio
async def test_websocket_invalid_typed_header_rejects_upgrade(injection_api):
    """Test a bad typed header value rejects the upgrade and names the header."""
    with pytest.raises(ValueError, match="Header 'x-count'"):
        async with WebSocketTestClient(injection_api, "/ws/inject/typed", headers={"X-Count": "abc"}):
            pass


@pytest.mark.asyncio
async def test_websocket_invalid_typed_cookie_rejects_upgrade(injection_api):
    """Test a bad typed cookie value rejects the upgrade and names the cookie."""
    headers = {"X-Count": "1", "Cookie": "page=last"}
    with pytest.raises(ValueError, match="Cookie 'page'"):
        async with WebSocketTestClient(injection_api, "/ws/inject/typed", headers=headers):
            pass


TOO_LONG = "Parameter too long: 8193 bytes (max 8192 bytes)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "headers", "detail"),
    [
        ("/ws/inject/header", {"Authorization": "x" * 8193}, f"Header 'authorization': {TOO_LONG}"),
        ("/ws/inject/cookie", {"Cookie": f"session={'x' * 8193}"}, f"Cookie 'session': {TOO_LONG}"),
        ("/ws/inject/typed", {"X-Count": "1" * 8193}, f"Header 'x-count': {TOO_LONG}"),
        ("/ws/inject/typed", {"X-Count": "1", "Cookie": f"page={'1' * 8193}"}, f"Cookie 'page': {TOO_LONG}"),
    ],
)
async def test_websocket_declared_header_or_cookie_over_max_param_length_rejects_upgrade(
    injection_api, path, headers, detail
):
    """DJANGO_BOLT_MAX_PARAM_LENGTH checks each declared header and cookie, also a string, as for an HTTP route."""
    with pytest.raises(ValueError, match=f"^{re.escape(detail)}$"):
        async with WebSocketTestClient(injection_api, path, headers=headers):
            pass


@pytest.mark.asyncio
async def test_websocket_undeclared_header_or_cookie_over_max_param_length_passes(injection_api):
    """DJANGO_BOLT_MAX_PARAM_LENGTH does not check a header or cookie that the handler does not declare."""
    headers = {"X-Big": "x" * 9000, "Cookie": f"big={'x' * 9000}; session=s"}
    async with WebSocketTestClient(injection_api, "/ws/inject/cookie", headers=headers) as ws:
        response = await ws.receive_json()
        assert response == {"session_id": "s", "theme": "light"}


@pytest.mark.asyncio
async def test_websocket_repeated_cookie_name_gives_the_last_value(injection_api):
    """A handshake checks and gives the last value of a cookie name, as an HTTP route does."""
    headers = {"Cookie": f"session={'x' * 8193}; session=last"}
    async with WebSocketTestClient(injection_api, "/ws/inject/cookie", headers=headers) as ws:
        response = await ws.receive_json()
        assert response == {"session_id": "last", "theme": "light"}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["日本", "hello world"])
async def test_websocket_query_string_that_a_client_encodes_opens(value):
    """A browser percent-encodes these characters. The test client takes them as they are."""
    api = BoltAPI()

    @api.websocket("/ws/q")
    async def handler(websocket: WebSocket, q: str):
        await websocket.accept()
        await websocket.send_text(q)

    async with WebSocketTestClient(api, "/ws/q", query_string=f"q={value}") as ws:
        assert await ws.receive_text() == value


@pytest.mark.asyncio
async def test_websocket_target_that_the_server_cannot_parse_is_rejected_with_400():
    api = BoltAPI()

    @api.websocket("/ws/q")
    async def handler(websocket: WebSocket):
        await websocket.accept()

    with pytest.raises(HandshakeRejected) as rejected:
        async with WebSocketTestClient(api, "/ws/q", query_string="q=<a>\\"):
            pass
    assert rejected.value.status_code == 400


@pytest.mark.asyncio
async def test_websocket_invalid_typed_query_rejects_upgrade(injection_api):
    """Test a bad typed query value rejects the upgrade and names the parameter."""
    with pytest.raises(ValueError, match="Query parameter 'limit': Invalid integer 'abc'"):
        async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=t&limit=abc"):
            pass


@pytest.mark.asyncio
async def test_websocket_invalid_typed_path_rejects_upgrade(injection_api):
    """Test a bad typed path value rejects the upgrade and names the parameter."""
    headers = {"Authorization": "Bearer t", "Cookie": "session=s"}
    with pytest.raises(ValueError, match="Path parameter 'room_id': Invalid integer 'abc'"):
        async with WebSocketTestClient(injection_api, "/ws/inject/mixed/abc", query_string="token=t", headers=headers):
            pass


@pytest.mark.asyncio
async def test_websocket_typed_path_value_is_url_decoded(injection_api):
    """Test an encoded typed path value is decoded before it converts, as for an HTTP route."""
    headers = {"Authorization": "Bearer t", "Cookie": "session=s"}
    async with WebSocketTestClient(
        injection_api, "/ws/inject/mixed/%34%32", query_string="token=t", headers=headers
    ) as ws:
        response = await ws.receive_json()
        assert response["room_id"] == 42
        assert response["room_id_type"] == "int"


@pytest.mark.asyncio
async def test_websocket_repeated_query_key_keeps_last_value(injection_api):
    """Test the last value of a repeated query key wins, and only it is checked, as for an HTTP route."""
    async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=t&limit=abc&limit=5") as ws:
        response = await ws.receive_json()
        assert response["limit"] == 5
        assert response["limit_type"] == "int"

    with pytest.raises(ValueError, match="Query parameter 'limit': Invalid integer 'abc'"):
        async with WebSocketTestClient(injection_api, "/ws/inject/query", query_string="token=t&limit=5&limit=abc"):
            pass


@pytest.mark.asyncio
async def test_websocket_mixed_injection(injection_api):
    """Test combined path, query, header, and cookie parameter injection."""
    headers = {
        "Authorization": "Bearer mix-token",
        "Cookie": "session=mix-session",
    }
    async with WebSocketTestClient(
        injection_api, "/ws/inject/mixed/42", query_string="token=mix-query-token", headers=headers
    ) as ws:
        response = await ws.receive_json()
        # Path param with type coercion
        assert response["room_id"] == 42
        assert response["room_id_type"] == "int"
        # Query param
        assert response["token"] == "mix-query-token"
        # Header param
        assert response["authorization"] == "Bearer mix-token"
        # Cookie param
        assert response["session"] == "mix-session"


# --- The WebSocket parameter ---


class AppWebSocket(WebSocket):
    """A subclass of WebSocket for an annotation."""


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["annotated", "subclass"])
async def test_websocket_parameter_may_be_annotated_or_a_subclass(kind):
    """The handler gets the socket for `Annotated[WebSocket, ...]` and for a subclass. The next parameter binds as usual."""
    api = BoltAPI()

    @api.websocket("/ws/annotated")
    async def annotated(websocket: Annotated[WebSocket, "the socket"], room: str = "lobby"):
        await websocket.accept()
        await websocket.send_text(room)

    @api.websocket("/ws/subclass")
    async def subclass(websocket: AppWebSocket, room: str = "lobby"):
        await websocket.accept()
        await websocket.send_text(room)

    async with WebSocketTestClient(api, f"/ws/{kind}", query_string="room=blue") as ws:
        assert await ws.receive_text() == "blue"


class _RoomHandlers:
    """A callable object and a method, as WebSocket handlers."""

    async def __call__(self, websocket: WebSocket, room: str):
        await websocket.accept()
        await websocket.send_text(f"call:{room}")

    async def method(self, websocket: WebSocket, room: str):
        await websocket.accept()
        await websocket.send_text(f"method:{room}")


class _SyncCallable:
    def __call__(self, websocket: WebSocket):
        """A sync `__call__` is not a WebSocket handler."""


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["call", "method"])
async def test_websocket_handler_may_be_a_callable_object_or_a_bound_method(kind):
    """The route registers the bound method, as an HTTP route does. The decorator returns the object."""
    api = BoltAPI()
    handlers = _RoomHandlers()
    handler = handlers if kind == "call" else handlers.method

    assert api.websocket("/ws/{room}")(handler) is handler
    # The mark is on the method that the route registered.
    assert (handlers.__call__ if kind == "call" else handler)._is_websocket_handler is True

    async with WebSocketTestClient(api, "/ws/blue") as ws:
        assert await ws.receive_text() == f"{kind}:blue"


def test_websocket_handler_that_is_a_partial_raises_a_clear_error():
    async def handler(websocket: WebSocket, room: str = "lobby"):
        await websocket.accept()

    api = BoltAPI()
    with pytest.raises(TypeError, match="A route handler cannot be a functools.partial"):
        api.websocket("/ws/partial")(functools.partial(handler, room="blue"))


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        ("handler", "A route handler must be callable, not str 'handler'"),
        (_SyncCallable(), "WebSocket handler '_SyncCallable.__call__' must be an async function"),
    ],
)
def test_websocket_handler_that_cannot_run_raises_a_clear_error(handler, message):
    api = BoltAPI()
    with pytest.raises(TypeError, match=message):
        api.websocket("/ws/bad")(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/ws/bare-websocket", "/ws/bare-ws"])
async def test_websocket_parameter_may_have_no_annotation(route):
    """A first parameter named `websocket` or `ws` with no annotation is the socket. The next one binds as usual."""
    api = BoltAPI()

    @api.websocket("/ws/bare-websocket")
    async def named_websocket(websocket, room: str = "lobby"):
        await websocket.accept()
        await websocket.send_text(room)

    @api.websocket("/ws/bare-ws")
    async def named_ws(ws, room: str = "lobby"):
        await ws.accept()
        await ws.send_text(room)

    async with WebSocketTestClient(api, route, query_string="room=blue") as ws:
        assert await ws.receive_text() == "blue"
