"""WebSocket connection type - FastAPI-like interface."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs

import msgspec

from .. import _json
from .close_codes import CloseCode, check_close_frame
from .exceptions import WebSocketDisconnect, WebSocketException
from .state import WebSocketState

if TYPE_CHECKING:
    from collections.abc import Mapping


class WebSocket:
    """
    WebSocket connection object with FastAPI-like interface.

    Usage:
        @api.websocket("/ws")
        async def websocket_endpoint(websocket: WebSocket):
            await websocket.accept()
            while True:
                data = await websocket.receive_text()
                await websocket.send_text(f"Echo: {data}")
    """

    def __init__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        self._scope = scope
        self._receive = receive
        self._send = send
        # The only lifecycle field. See ``WebSocketState`` for the transitions.
        self._state = WebSocketState.CONNECTING

    @property
    def state(self) -> WebSocketState:
        """Current connection state."""
        return self._state

    @property
    def url(self) -> str:
        """The WebSocket URL."""
        return self._scope.get("path", "/")

    @property
    def path(self) -> str:
        """The URL path. With ``FORCE_SCRIPT_NAME``, the script name comes first, as in ``request.path``."""
        return self._scope.get("path", "/")

    @property
    def path_info(self) -> str:
        """The URL path without the script name (``root_path`` of the scope). The router matched it."""
        path = self._scope.get("path", "/")
        root_path = self._scope.get("root_path", "")
        return path[len(root_path) :] if root_path and path.startswith(root_path) else path

    @property
    def query_string(self) -> bytes:
        """Raw query string as bytes."""
        return self._scope.get("query_string", b"")

    @property
    def path_params(self) -> dict[str, str]:
        """Path parameters extracted from the URL."""
        return self._scope.get("path_params", {})

    @property
    def headers(self) -> Mapping[str, str]:
        """Request headers."""
        return self._scope.get("headers", {})

    @property
    def query_params(self) -> dict[str, str]:
        """Query parameters parsed from query string."""
        if not hasattr(self, "_query_params"):
            qs = self.query_string.decode("utf-8", errors="replace")
            parsed = parse_qs(qs, keep_blank_values=True)
            self._query_params = {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}
        return self._query_params

    @property
    def cookies(self) -> dict[str, str]:
        """Request cookies."""
        return self._scope.get("cookies", {})

    @property
    def subprotocols(self) -> list[str]:
        """Subprotocols that the client requested, in order of preference."""
        return self._scope.get("subprotocols", [])

    @property
    def client(self) -> tuple[str, int] | None:
        """Client address as (host, port) tuple."""
        return self._scope.get("client")

    async def accept(
        self,
        subprotocol: str | None = None,
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        """
        Accept the WebSocket connection.

        Call it before you send or receive messages. A second call does nothing.
        A call after close raises ``RuntimeError``.

        Args:
            subprotocol: One of ``subprotocols``. The server sends it in the
                ``Sec-WebSocket-Protocol`` header of the 101 response.
            headers: Extra ``(name, value)`` byte pairs for the 101 response.
        """
        if self._state is WebSocketState.CONNECTED:
            return
        if self._state is WebSocketState.DISCONNECTED:
            raise RuntimeError("WebSocket is closed: accept() cannot open it again")

        message: dict[str, Any] = {"type": "websocket.accept"}
        if subprotocol is not None:
            message["subprotocol"] = subprotocol
        if headers is not None:
            message["headers"] = headers

        await self._send(message)
        self._state = WebSocketState.CONNECTED

    async def receive(self) -> dict[str, Any]:
        """
        Receive a raw WebSocket message.

        Returns a dict with 'type' key indicating message type. Before
        ``accept()``, the first call returns the ``websocket.connect`` event.
        """
        if self._state is WebSocketState.DISCONNECTED:
            raise WebSocketDisconnect(CloseCode.NORMAL)

        message = await self._receive()
        message_type = message.get("type", "")

        if message_type == "websocket.disconnect":
            self._state = WebSocketState.DISCONNECTED
            code = message.get("code", CloseCode.NORMAL)
            raise WebSocketDisconnect(code=code)

        return message

    async def _receive_data(self) -> dict[str, Any]:
        """Receive a data message. Only an accepted connection has data messages."""
        if self._state is WebSocketState.CONNECTING:
            raise RuntimeError("WebSocket is not accepted: call accept() before receive()")
        return await self.receive()

    async def receive_text(self) -> str:
        """
        Receive a text message.

        A binary frame raises ``WebSocketException`` with code 1003. The
        connection stays open. Use ``receive()`` to read each frame type.
        """
        message = await self._receive_data()
        text = message.get("text")
        if text is None:
            raise WebSocketException(CloseCode.UNSUPPORTED_DATA, "receive_text() got a binary frame")
        return text

    async def receive_bytes(self) -> bytes:
        """
        Receive a binary message.

        A text frame raises ``WebSocketException`` with code 1003. The
        connection stays open. Use ``receive()`` to read each frame type.
        """
        message = await self._receive_data()
        data = message.get("bytes")
        if data is None:
            raise WebSocketException(CloseCode.UNSUPPORTED_DATA, "receive_bytes() got a text frame")
        return data

    async def receive_json(self, mode: str = "text") -> Any:
        """
        Receive and parse a JSON message.

        Args:
            mode: 'text' or 'binary' - how the JSON was sent

        Raises:
            msgspec.DecodeError: If the JSON is malformed, has invalid UTF-8, or
                has more than ``MAX_JSON_DEPTH`` levels
        """
        if mode == "text":
            data = await self.receive_text()
        else:
            data = await self.receive_bytes()
        return _json.decode(data)

    async def send(self, message: dict[str, Any]) -> None:
        """Send a raw WebSocket message."""
        if self._state is WebSocketState.CONNECTING:
            raise RuntimeError("WebSocket is not accepted: call accept() before send()")
        if self._state is WebSocketState.DISCONNECTED:
            raise RuntimeError("WebSocket is closed: send() is not possible")
        try:
            await self._send(message)
        except OSError as exc:
            # The server raises OSError when the client left (ASGI).
            self._state = WebSocketState.DISCONNECTED
            raise WebSocketDisconnect(CloseCode.ABNORMAL_CLOSURE) from exc

    async def send_text(self, data: str) -> None:
        """Send a text message."""
        await self.send({"type": "websocket.send", "text": data})

    async def send_bytes(self, data: bytes) -> None:
        """Send a binary message."""
        await self.send({"type": "websocket.send", "bytes": data})

    async def send_json(self, data: Any, mode: str = "text") -> None:
        """
        Send data as JSON.

        Args:
            data: Data to serialize as JSON
            mode: 'text' or 'binary' - how to send the JSON
        """
        text = msgspec.json.encode(data).decode("utf-8")
        if mode == "text":
            await self.send_text(text)
        else:
            await self.send_bytes(text.encode("utf-8"))

    async def close(
        self,
        code: int = CloseCode.NORMAL,
        reason: str = "",
    ) -> None:
        """
        Close the WebSocket connection.

        Args:
            code: WebSocket close code (default: 1000 Normal Closure). Use
                1000 to 1003, 1007 to 1014 or 3000 to 4999.
            reason: Human-readable close reason, at most 123 bytes of UTF-8

        Raises:
            ValueError: The code or the reason makes an invalid close frame
                (RFC 6455). The connection stays open.
        """
        if self._state is WebSocketState.DISCONNECTED:
            return
        check_close_frame(code, reason)

        # Close before accept refuses the handshake with 403.
        self._state = WebSocketState.DISCONNECTED
        # A client that left needs no close frame.
        with contextlib.suppress(OSError):
            await self._send(
                {
                    "type": "websocket.close",
                    "code": code,
                    "reason": reason,
                }
            )

    async def iter_text(self):
        """Async iterator for text messages. A binary frame raises, as in ``receive_text()``."""
        try:
            while True:
                yield await self.receive_text()
        except WebSocketDisconnect:
            return

    async def iter_bytes(self):
        """Async iterator for binary messages. A text frame raises, as in ``receive_bytes()``."""
        try:
            while True:
                yield await self.receive_bytes()
        except WebSocketDisconnect:
            return

    async def iter_json(self):
        """Async iterator for JSON messages."""
        try:
            while True:
                yield await self.receive_json()
        except WebSocketDisconnect:
            return
