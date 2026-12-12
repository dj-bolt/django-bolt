"""WebSocket testing utilities for django-bolt.

Provides test client for WebSocket endpoints without subprocess/network overhead.
Routes through Rust for path matching, authentication, and guard evaluation,
then uses mock ASGI interface for bidirectional message handling.

Usage:
    api = BoltAPI()

    @api.websocket("/ws/echo")
    async def echo(websocket: WebSocket):
        await websocket.accept()
        async for msg in websocket.iter_text():
            await websocket.send_text(f"Echo: {msg}")

    async with WebSocketTestClient(api, "/ws/echo") as ws:
        await ws.send_text("hello")
        response = await ws.receive_text()
        assert response == "Echo: hello"
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import weakref
from collections.abc import AsyncIterator, Callable
from typing import Any

from django_bolt import BoltAPI, _core
from django_bolt._script_prefix import asgi_mounts
from django_bolt._script_prefix import configure as configure_script_prefix
from django_bolt._urlconf import served_api
from django_bolt.exceptions import RequestValidationError
from django_bolt.websocket import CloseCode, WebSocket, WebSocketDisconnect, WebSocketException
from django_bolt.websocket.close_codes import check_close_frame
from django_bolt.websocket.handlers import build_websocket_request, invalid_request_detail

# Each WebSocketTestClient is one connection with its own test app. The
# connections to one API share its rate-limit buckets, as the connections to
# one server do. The buckets go away with the API.
_api_rate_limiters: weakref.WeakKeyDictionary[BoltAPI, _core.TestRateLimiters] = weakref.WeakKeyDictionary()


def _rate_limiters(api: BoltAPI) -> _core.TestRateLimiters:
    limiters = _api_rate_limiters.get(api)
    if limiters is None:
        limiters = _api_rate_limiters[api] = _core.TestRateLimiters()
    return limiters


# Seconds the client waits for the handler to accept or refuse the handshake.
HANDSHAKE_TIMEOUT = 5.0

# Seconds the client waits at its exit for the handler to end, before it cancels the handler.
HANDLER_EXIT_TIMEOUT = 1.0

# Response headers that the handshake sets. `accept(headers=...)` cannot set them, as on the server.
HANDSHAKE_HEADERS = frozenset(
    {b"sec-websocket-protocol", b"sec-websocket-accept", b"sec-websocket-extensions", b"upgrade", b"connection"}
)


class WebSocketTestClient:
    """Async WebSocket test client for django-bolt.

    This client routes through Rust for path matching, authentication, and
    guard evaluation (same as production), then uses mock ASGI receive/send
    for bidirectional message handling.

    Usage:
        async with WebSocketTestClient(api, "/ws/echo") as ws:
            await ws.send_text("hello")
            response = await ws.receive_text()
    """

    __test__ = False  # Tell pytest this is not a test class

    def __init__(
        self,
        api: BoltAPI,
        path: str,
        headers: dict[str, str] | None = None,
        query_string: str = "",
        subprotocols: list[str] | None = None,
        cors_allowed_origins: list[str] | None = None,
        read_django_settings: bool = True,
    ):
        """Initialize WebSocket test client.

        Args:
            api: BoltAPI instance with WebSocket routes
            path: WebSocket endpoint path (e.g., "/ws/echo")
            headers: Optional request headers. To authenticate, send the
                     credential that the server reads, such as
                     ``{"Authorization": "Bearer <token>"}``.
            query_string: Optional query string (without ?)
            subprotocols: Optional list of subprotocols to request
            cors_allowed_origins: Global CORS allowed origins for testing.
                                  If None and read_django_settings=True, reads from Django settings.
            read_django_settings: If True, read CORS settings from Django settings
                                 when cors_allowed_origins is None. Default True.
        """
        # runbolt serves an API that the URLconf mounts under its prefixes.
        self.api = served_api(api)
        # The served API is new for each client. The connections share the buckets of the API.
        self._rate_limit_api = api
        self.path = path
        self.headers = headers or {}
        self.query_string = query_string
        self.subprotocols = subprotocols or []

        # Build CORS config dict for Rust (same as HTTP TestClient)
        self._cors_allowed_origins = cors_allowed_origins
        self._read_django_settings = read_django_settings

        # Message queues for bidirectional communication
        self._client_to_server: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._server_to_client: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # Connection state
        self._accepted = False
        self._closed = False
        self._close_code: int | None = None
        self._accepted_subprotocol: str | None = None
        # BOLT_WS_MAX_MESSAGE_SIZE, as the server reads it. Rust gives it at connect.
        self._max_message_size = 0
        # The close frame after a message over the limit. The client gets it when the handler ends.
        self._too_large: dict[str, Any] | None = None
        self._requested_subprotocols: list[str] = []
        # The handshake decision: None on accept, an HTTP status or an error on refusal.
        self._handshake: asyncio.Future[int | BaseException | None] | None = None
        self._connect_sent = False
        self._handler_task: asyncio.Task | None = None
        self._handler_exception: Exception | None = None

        # Test app ID (set when used with TestClient context)
        self._app_id: int | None = None

    def _get_or_create_app_id(self) -> int:
        """Get or create a test app ID for Rust routing."""
        if self._app_id is not None:
            return self._app_id

        # FORCE_SCRIPT_NAME: the handler and its dependencies run with the script prefix, as in runbolt.
        script_prefix = configure_script_prefix()
        # Create a test app instance for this WebSocket test with CORS config
        # This ensures WebSocket origin validation uses same config as HTTP
        self._app_id = _core.create_test_app(
            self.api._dispatch,
            self._read_django_settings,
            self._cors_allowed_origins,
            None,
            self.api._rust_compression_config(),
            _rate_limiters(self._rate_limit_api),
            error_renderer=self.api._rust_error_renderer(script_prefix),
        )

        # Register WebSocket routes with pre-compiled injectors (same as production)
        ws_routes = self.api._rust_websocket_routes(script_prefix)
        self._injectors = {handler_id: injector for _path, handler_id, _handler, injector in ws_routes}
        if ws_routes:
            _core.register_test_websocket_routes(self._app_id, ws_routes)

        # Register ASGI mounts so an unmatched path can fall back to one
        if self.api._asgi_mounts:
            _core.register_test_asgi_mounts(self._app_id, asgi_mounts(self.api._asgi_mounts, script_prefix))

        # Register middleware metadata for guards/auth
        if self.api._handler_middleware:
            middleware_data = [(handler_id, meta) for handler_id, meta in self.api._handler_middleware.items()]
            _core.register_test_middleware_metadata(self._app_id, middleware_data)

        return self._app_id

    async def _cancel_handler_task(self) -> None:
        """Cancel the handler task if it still runs, and wait for it to stop."""
        if self._handler_task and not self._handler_task.done():
            self._handler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._handler_task

    def _cleanup_app(self) -> None:
        """Cleanup test app instance."""
        if self._app_id is not None:
            with contextlib.suppress(Exception):
                _core.destroy_test_app(self._app_id)
            self._app_id = None

    def _find_handler_via_rust(self) -> tuple[bool, int, Callable, dict[str, Any], dict[str, Any]]:
        """Find WebSocket handler and build scope via Rust.

        Routes through Rust for the checks of the request head, path matching,
        auth, and guard evaluation.

        Returns:
            Tuple of (is_asgi_mount, handler_id, handler, path_params, scope).
            It also keeps the message size limit of the server.

        Raises:
            HandshakeRejected: With the status of the server when it refuses the
                handshake before the upgrade: 400 for an invalid Host or a target
                that names another host, 431 for a head over a header limit, 404
                when no WebSocket route and no mounted app matches the path
            PermissionError: If guards fail
        """
        app_id = self._get_or_create_app_id()

        # Build headers list for Rust. Rust parses the subprotocols into the scope.
        # An HTTP server removes the spaces and tabs around a header value.
        headers_list = [(name, value.strip(" \t")) for name, value in self.headers.items()]
        if self.subprotocols:
            headers_list.append(("sec-websocket-protocol", ", ".join(self.subprotocols)))

        try:
            (
                rejected,
                is_asgi_mount,
                handler_id,
                handler,
                path_params,
                scope,
                self._max_message_size,
            ) = _core.handle_test_websocket(
                app_id,
                self.path,
                headers_list,
                self.query_string if self.query_string else None,
            )
        except PermissionError as e:
            # Re-raise permission errors from Rust
            raise PermissionError(f"WebSocket connection denied: {e}") from e

        if rejected is not None:
            # The server answers the handshake with this status, and opens no connection.
            raise HandshakeRejected(rejected)

        # Convert path_params from Rust dict to Python dict
        path_params_dict = dict(path_params) if path_params else {}

        # Convert scope from Rust dict to Python dict
        scope_dict = dict(scope) if scope else {}

        return is_asgi_mount, handler_id, handler, path_params_dict, scope_dict

    def _handshake_decided(self) -> bool:
        """Whether the handler accepted, refused or failed the handshake."""
        return self._handshake is not None and self._handshake.done()

    def _decide(self, outcome: int | BaseException | None) -> None:
        """Record the handshake decision. The first decision wins."""
        if self._handshake is not None and not self._handshake.done():
            self._handshake.set_result(outcome)

    async def _receive(self) -> dict[str, Any]:
        """ASGI receive callable - gets messages from client queue."""
        # ASGI: the first receive before accept gives `websocket.connect`, as on the server.
        if not self._accepted and not self._connect_sent:
            self._connect_sent = True
            return {"type": "websocket.connect"}
        return await self._client_to_server.get()

    async def _send(self, message: dict[str, Any]) -> None:
        """ASGI send callable - puts messages to server queue.

        It refuses the messages that the server refuses, with the same errors.
        """
        if "type" not in message:
            raise KeyError("Missing 'type' key")
        msg_type = message["type"]

        if msg_type == "websocket.accept":
            subprotocol = message.get("subprotocol")
            # The server rejects a subprotocol that the client did not request (RFC 6455).
            if subprotocol is not None and subprotocol not in self._requested_subprotocols:
                raise ValueError(
                    f"Subprotocol '{subprotocol}' was not requested by the client "
                    f"(requested: {self._requested_subprotocols})"
                )
            for name, _value in message.get("headers") or ():
                if name.lower() in HANDSHAKE_HEADERS:
                    raise ValueError(
                        f"The handshake sets the '{name.decode()}' header. "
                        "Use accept(subprotocol=...) to select a subprotocol."
                    )
            if self._handshake_decided():
                raise RuntimeError("WebSocket handshake is already complete")
            self._accepted = True
            self._accepted_subprotocol = subprotocol
            self._decide(None)

        elif msg_type == "websocket.send":
            # The server reads 'text' first. It reads 'bytes' only when 'text' is absent.
            if "text" in message:
                if not isinstance(message["text"], str):
                    raise TypeError(f"websocket.send 'text' must be str, not {type(message['text']).__name__}")
            elif "bytes" in message:
                if not isinstance(message["bytes"], (bytes, bytearray)):
                    raise TypeError(f"websocket.send 'bytes' must be bytes, not {type(message['bytes']).__name__}")
            else:
                raise ValueError("websocket.send requires 'text' or 'bytes'")
            if not self._accepted:
                if not self._handshake_decided():
                    raise RuntimeError("WebSocket is not accepted: call accept() before send")
                # The server refused the upgrade, so no client is there.
                raise ConnectionResetError("WebSocket client disconnected")
            if self._closed:
                # The app closed the connection or the client left, so no client is there.
                raise ConnectionResetError("WebSocket client disconnected")

        elif msg_type == "websocket.close":
            # The server refuses a close that makes an invalid close frame.
            # The ASGI specification permits None for the reason.
            reason = message.get("reason")
            check_close_frame(message.get("code", CloseCode.NORMAL), "" if reason is None else reason)
            # Close before accept refuses the handshake with 403, as on the server.
            if not self._accepted:
                self._decide(403)
            # After a message over the limit, the server sends its own close frame.
            if self._too_large is not None:
                message = self._too_large
            self._closed = True
            self._close_code = message.get("code", CloseCode.NORMAL)

        else:
            raise ValueError(f"Unknown message type: {msg_type}")

        # Put all messages in queue for client to receive
        await self._server_to_client.put(message)

    async def __aenter__(self) -> WebSocketTestClient:
        """Enter async context - start the WebSocket handler.

        Routes through Rust for path matching, authentication, and guard evaluation.
        Uses the same production code path as Rust for parameter injection.
        Python does not call ``__aexit__`` when the entry fails, so a failed
        entry stops the handler task and destroys the test app here.
        """
        try:
            return await self._enter()
        except BaseException:
            await self._cancel_handler_task()
            self._cleanup_app()
            raise

    async def _enter(self) -> WebSocketTestClient:
        # Use Rust for path matching, auth, and guard evaluation
        (
            is_asgi_mount,
            handler_id,
            handler,
            path_params,
            scope,
        ) = self._find_handler_via_rust()

        self._requested_subprotocols = scope["subprotocols"]

        if is_asgi_mount:
            # A mounted app takes the raw triple. Its first receive gets websocket.connect.
            await self._start_handler(handler, [scope, self._receive, self._send], {})
            return self

        # A revoked token fails the handshake, as the server checks before the upgrade.
        revocation_auth = scope.pop("_bolt_revocation_auth", None)
        if revocation_auth is not None:
            check = self.api._handler_middleware[handler_id]["websocket_revocation_check"]
            if await check(revocation_auth):
                raise PermissionError("WebSocket connection denied: Token has been revoked")

        # Create WebSocket instance
        ws = WebSocket(scope, self._receive, self._send)

        # Use production code path for parameter injection
        # This ensures tests actually verify the injector implementation

        # Build request dict from scope (same as Rust's build_websocket_request call)
        request = build_websocket_request(scope)

        # Call the pre-compiled injector of the route to get (args, kwargs), as
        # Rust does. The server calls it with no await, so this client does the same.
        try:
            args, kwargs = self._injectors[handler_id](request)
        except RequestValidationError as error:
            raise _invalid_request(error) from error

        # Prepend websocket to args (same as Rust does)
        args = [ws] + list(args)

        await self._start_handler(handler, args, kwargs)
        return self

    async def _start_handler(self, handler: Callable, args: list, kwargs: dict) -> None:
        """Start the handler and wait for its handshake decision, as the server does.

        The server sends the 101 only on accept. A refusal raises here.
        """
        self._handshake = asyncio.get_running_loop().create_future()
        self._handler_task = asyncio.create_task(self._run_handler(handler, args, kwargs))
        try:
            outcome = await asyncio.wait_for(asyncio.shield(self._handshake), HANDSHAKE_TIMEOUT)
        except TimeoutError as e:
            raise TimeoutError(f"The WebSocket handler did not accept or close within {HANDSHAKE_TIMEOUT}s") from e
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is not None:
            raise HandshakeRejected(outcome)

    async def _run_handler(self, handler: Callable, args: list, kwargs: dict) -> None:
        """Run the handler, recording any error as an internal-error close."""
        try:
            await handler(*args, **kwargs)
        except WebSocketDisconnect as e:
            # It reports that the client left. It asks for no close.
            await self._handler_failed(e)
        except WebSocketException as e:
            if not self._accepted:
                # A raised WebSocketException refuses the handshake with 403, as on the server.
                self._decide(403)
            elif not self._closed:
                try:
                    check_close_frame(e.code, e.reason)
                except ValueError as invalid:
                    # The handler changed the code or the reason after it made the
                    # exception. This is an error of the handler, as on the server.
                    await self._handler_failed(invalid)
                else:
                    # After accept, it closes the connection with its code and reason.
                    await self._server_to_client.put(
                        self._too_large or {"type": "websocket.close", "code": e.code, "reason": e.reason}
                    )
        except Exception as e:
            await self._handler_failed(e)
        else:
            # A return before accept refuses the handshake with 403.
            self._decide(403)
            # A return after accept with no close ends the connection with 1000, as on the server.
            # The client is closed when it reads this message, after the messages before it.
            if self._accepted and not self._closed:
                await self._server_to_client.put(
                    self._too_large or {"type": "websocket.close", "code": CloseCode.NORMAL}
                )

    async def _handler_failed(self, error: Exception) -> None:
        """Record an error of the handler: a failed handshake, or a close with 1011."""
        if not self._accepted:
            # An error before accept fails the handshake, as the server answers 500.
            # A refused request value fails it as a refused scalar does.
            if isinstance(error, RequestValidationError):
                try:
                    error = _invalid_request(error)
                except Exception:
                    # The detail cannot be made, for example for RequestValidationError(None).
                    # The handshake fails with the error itself, as for another error.
                    self._decide(error)
                    return
            self._decide(error)
            return
        # The server does not report a client that left as a handler error.
        if not isinstance(error, (WebSocketDisconnect, ConnectionResetError)):
            self._handler_exception = error
        # Send disconnect on error
        if not self._closed:
            close = self._too_large or {
                "type": "websocket.close",
                "code": CloseCode.INTERNAL_ERROR,
                # The reason that the server sends for a handler error.
                "reason": "Internal error",
            }
            await self._server_to_client.put(close)
            self._closed = True
            self._close_code = close["code"]

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Exit async context - close connection and cleanup.

        The handler gets the disconnect and can end, as on the server. A
        handler that still runs after ``HANDLER_EXIT_TIMEOUT`` seconds is
        cancelled.
        """
        if not self._closed:
            # Send disconnect to handler
            await self._client_to_server.put(
                {
                    "type": "websocket.disconnect",
                    "code": CloseCode.NORMAL,
                }
            )
            self._closed = True

        # The server lets the handler run after the client leaves. Give the
        # handler the time to read the disconnect and to end.
        if self._handler_task is not None:
            await asyncio.wait({self._handler_task}, timeout=HANDLER_EXIT_TIMEOUT)
        await self._cancel_handler_task()

        # Cleanup test app instance
        self._cleanup_app()

        # Re-raise handler exception if any
        if self._handler_exception and exc_type is None:
            raise self._handler_exception

    @property
    def accepted(self) -> bool:
        """Whether the connection has been accepted."""
        return self._accepted

    @property
    def closed(self) -> bool:
        """Whether the connection has been closed."""
        return self._closed

    @property
    def close_code(self) -> int | None:
        """Close code if connection was closed."""
        return self._close_code

    @property
    def accepted_subprotocol(self) -> str | None:
        """Subprotocol accepted by server."""
        return self._accepted_subprotocol

    async def send_text(self, data: str) -> None:
        """Send a text message to the server.

        A message over ``BOLT_WS_MAX_MESSAGE_SIZE`` bytes of UTF-8 closes the connection with 1009.
        """
        if self._closed:
            raise RuntimeError("WebSocket is closed")
        await self._send_message({"type": "websocket.receive", "text": data}, len(data.encode("utf-8")))

    async def send_bytes(self, data: bytes) -> None:
        """Send a binary message to the server.

        A message over ``BOLT_WS_MAX_MESSAGE_SIZE`` bytes closes the connection with 1009.
        """
        if self._closed:
            raise RuntimeError("WebSocket is closed")
        await self._send_message({"type": "websocket.receive", "bytes": data}, len(data))

    async def _send_message(self, message: dict[str, Any], size: int) -> None:
        """Give a message of ``size`` bytes to the handler, as the server does."""
        if self._too_large is not None:
            # The server reads no more frames after a message over the limit.
            return
        if size > self._max_message_size:
            # The server refuses the message. The handler gets the earlier messages,
            # then WebSocketDisconnect with 1009. The replies to the earlier messages
            # go to the client, then the close frame.
            self._too_large = {
                "type": "websocket.close",
                "code": CloseCode.MESSAGE_TOO_BIG,
                "reason": "Message too large",
            }
            message = {"type": "websocket.disconnect", "code": CloseCode.MESSAGE_TOO_BIG}
        await self._client_to_server.put(message)
        # Give handler time to process
        await asyncio.sleep(0)

    async def send_json(self, data: Any, mode: str = "text") -> None:
        """Send JSON data to the server."""
        text = json.dumps(data, separators=(",", ":"))
        if mode == "text":
            await self.send_text(text)
        else:
            await self.send_bytes(text.encode("utf-8"))

    async def receive(self, timeout: float = 5.0) -> dict[str, Any]:
        """Receive a raw message from the server.

        A closed connection gets no more messages. When its queue is empty,
        this raises ``ConnectionClosed`` at once.
        """
        if self._closed and self._server_to_client.empty():
            raise ConnectionClosed(self._close_code if self._close_code is not None else CloseCode.NORMAL)
        try:
            return await asyncio.wait_for(self._server_to_client.get(), timeout=timeout)
        except TimeoutError as e:
            raise TimeoutError(f"No message received within {timeout}s") from e

    async def receive_text(self, timeout: float = 5.0) -> str:
        """Receive a text message from the server."""
        while True:
            msg = await self.receive(timeout=timeout)
            msg_type = msg.get("type", "")

            if msg_type == "websocket.send":
                if "text" in msg:
                    return msg["text"]
                elif "bytes" in msg:
                    return msg["bytes"].decode("utf-8")
            elif msg_type == "websocket.close":
                self._closed = True
                self._close_code = msg.get("code", CloseCode.NORMAL)
                raise ConnectionClosed(self._close_code, msg.get("reason", ""))
            elif msg_type == "websocket.accept":
                # Skip accept messages
                continue
            else:
                # Unknown message type, skip
                continue

    async def receive_bytes(self, timeout: float = 5.0) -> bytes:
        """Receive a binary message from the server."""
        while True:
            msg = await self.receive(timeout=timeout)
            msg_type = msg.get("type", "")

            if msg_type == "websocket.send":
                if "bytes" in msg:
                    return msg["bytes"]
                elif "text" in msg:
                    return msg["text"].encode("utf-8")
            elif msg_type == "websocket.close":
                self._closed = True
                self._close_code = msg.get("code", CloseCode.NORMAL)
                raise ConnectionClosed(self._close_code, msg.get("reason", ""))
            elif msg_type == "websocket.accept":
                continue
            else:
                continue

    async def receive_json(self, timeout: float = 5.0, mode: str = "text") -> Any:
        """Receive and parse JSON from the server."""
        if mode == "text":
            data = await self.receive_text(timeout=timeout)
        else:
            data = await self.receive_bytes(timeout=timeout)
            data = data.decode("utf-8")
        return json.loads(data)

    async def close(self, code: int = CloseCode.NORMAL) -> None:
        """Close the WebSocket connection."""
        if not self._closed:
            await self._client_to_server.put(
                {
                    "type": "websocket.disconnect",
                    "code": code,
                }
            )
            self._closed = True
            self._close_code = code

    async def iter_text(self, timeout: float = 5.0) -> AsyncIterator[str]:
        """Async iterator for text messages. It stops at the close or at a timeout."""
        while True:
            try:
                yield await self.receive_text(timeout=timeout)
            except (ConnectionClosed, TimeoutError):
                break

    async def iter_bytes(self, timeout: float = 5.0) -> AsyncIterator[bytes]:
        """Async iterator for binary messages. It stops at the close or at a timeout."""
        while True:
            try:
                yield await self.receive_bytes(timeout=timeout)
            except (ConnectionClosed, TimeoutError):
                break

    async def iter_json(self, timeout: float = 5.0) -> AsyncIterator[Any]:
        """Async iterator for JSON messages. It stops at the close or at a timeout."""
        while True:
            try:
                yield await self.receive_json(timeout=timeout)
            except (ConnectionClosed, TimeoutError):
                break


def _invalid_request(error: RequestValidationError) -> ValueError:
    """Give the ValueError that Rust raises for a refused scalar, for a value that an extractor refused.

    The server answers 400 for both.
    """
    invalid = ValueError(invalid_request_detail(error))
    invalid.__cause__ = error
    return invalid


class HandshakeRejected(Exception):
    """Raised when the handler refuses the WebSocket handshake.

    The server answers the upgrade with ``status_code`` and opens no connection.
    """

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"WebSocket handshake rejected with HTTP {status_code}")


class ConnectionClosed(Exception):
    """Raised when WebSocket connection is closed."""

    def __init__(self, code: int = CloseCode.NORMAL, reason: str = ""):
        self.code = code
        self.reason = reason
        super().__init__(f"WebSocket closed with code {code}: {reason}")


# For backwards compatibility and convenience
WebSocketClient = WebSocketTestClient
