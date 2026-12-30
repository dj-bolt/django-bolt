import re
from collections.abc import Sequence
from http import HTTPStatus
from typing import Any

from ._json import invalid_utf8_error, is_invalid_utf8


class BoltException(Exception):
    """Base exception class for all Django-Bolt exceptions."""

    detail: str

    def __init__(self, *args: Any, detail: str = "") -> None:
        """Initialize BoltException.

        Args:
            *args: Additional arguments
            detail: Exception detail message
        """
        str_args = [str(arg) for arg in args if arg]
        if not detail:
            if str_args:
                detail, *str_args = str_args
            elif hasattr(self, "detail"):
                detail = self.detail
        self.detail = detail
        super().__init__(*str_args)

    def __repr__(self) -> str:
        if self.detail:
            return f"{self.__class__.__name__} - {self.detail}"
        return self.__class__.__name__

    def __str__(self) -> str:
        return " ".join((*self.args, self.detail)).strip()


def _str_header_values(headers: dict[str, Any]) -> dict[str, str]:
    """Convert each number value of ``headers`` to a str, for example ``{"Retry-After": 30}``.

    A header of another type raises TypeError here, where the application
    makes the exception. Without this check, the response became a 500.
    The dict of the caller does not change.
    """
    for name, value in headers.items():
        if not isinstance(name, str):
            raise TypeError(f"The name of a header must be a str, not {type(name).__name__}")
        if isinstance(value, str):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"The value of the header {name!r} must be a str or a number, not {type(value).__name__}")
        headers = {**headers, name: str(value)}
    return headers


def _status_phrase(status_code: int) -> str:
    """The standard phrase of a status. A status with no standard phrase, such as 499, gets the phrase of its class."""
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        if 400 <= status_code <= 499:
            return "Client Error"
        if 500 <= status_code <= 599:
            return "Server Error"
        return "Unknown Status"


class HTTPException(BoltException):
    """Base exception for HTTP error responses.

    These exceptions carry information to construct an HTTP response.
    """

    status_code: int = 500
    """HTTP status code for this exception."""
    detail: str | dict[str, Any] | list[Any] = ""
    """Exception details or message. A dict or a list is sent as a JSON value."""
    headers: dict[str, str]
    """Headers to attach to the response."""
    extra: dict[str, Any] | list[Any] | None = None
    """Additional data to include in the response."""
    body: Any = None
    """Typed response body. When set, it replaces the ``detail`` envelope."""

    def __init__(
        self,
        status_code: int | str | None = None,
        detail: Any | None = None,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | list[Any] | None = None,
        *,
        body: Any = None,
    ):
        """Initialize HTTPException.

        Args:
            status_code: HTTP status code (defaults to class status_code). A str
                here is the detail, and the status is the class status_code.
            detail: Exception details or message. A dict or a list goes to
                the response as a JSON value. A value of another type becomes its text.
                An empty detail gives the standard phrase of the status.
            headers: HTTP headers to include in response. A number value
                becomes a str. A value of another type raises TypeError.
            extra: Additional data to include in response
            body: Typed body (for example a msgspec Struct). Encoded as-is,
                not validated. Declare its schema with ``response_model={code: Type}``.
        """
        # A str in the first position is the detail, as for BoltException: NotFound("User not found").
        if isinstance(status_code, str):
            if detail is not None:
                raise TypeError(
                    f"{type(self).__name__} status_code must be an int, not {status_code!r}. "
                    "A str in the first position is the detail, and then there is no second detail."
                )
            status_code, detail = None, status_code

        # Handle detail
        if detail is None:
            detail = ""
        # A dict or a list is a JSON value of the body. Its str() is a Python repr, which no client can read.
        detail_str = (detail if isinstance(detail, (dict, list)) else str(detail)) if detail else ""

        super().__init__(detail=detail_str)

        self.status_code = status_code if status_code is not None else self.status_code
        self.detail = detail_str if detail_str else _status_phrase(self.status_code)
        self.headers = _str_header_values(headers) if headers else {}
        self.extra = extra
        self.body = body

        # Update args for better error messages
        self.args = (f"{self.status_code}: {self.detail}",)

    def __repr__(self) -> str:
        return f"{self.status_code} - {self.__class__.__name__} - {self.detail}"

    def __str__(self) -> str:
        return f"{self.status_code}: {self.detail}"


class ValidationException(BoltException, ValueError):
    """Base exception for validation errors."""

    def __init__(self, errors: Sequence[Any]) -> None:
        """Initialize ValidationException.

        Args:
            errors: Sequence of validation errors
        """
        self._errors = errors
        super().__init__(detail="Validation error")

    def errors(self) -> Sequence[Any]:
        """Return validation errors."""
        return self._errors


class SerializationError(BoltException, ValueError):
    """Server-side serialization misuse or unsupported serializer state."""


class UnloadedRelationError(SerializationError):
    """A sync serializer path needs an unloaded Django relation."""


class RequestValidationError(ValidationException):
    """Request data validation error.

    Raised when request data (body, query params, headers, etc.) fails validation.
    """

    def __init__(self, errors: Sequence[Any], *, body: Any = None) -> None:
        """Initialize RequestValidationError.

        Args:
            errors: Sequence of validation errors
            body: The request body that failed validation
        """
        super().__init__(errors)
        self.body = body

    def __str__(self) -> str:
        """Return string representation with all error messages."""
        messages = []
        for err in self._errors:
            if isinstance(err, dict):
                loc = ".".join(str(x) for x in err.get("loc", []))
                msg = err.get("msg", "")
                if loc:
                    messages.append(f"{loc}: {msg}")
                else:
                    messages.append(msg)
            else:
                messages.append(str(err))
        return "; ".join(messages) if messages else "Validation error"


class ResponseValidationError(ValidationException):
    """Response data validation error.

    Raised when handler return value fails validation against response_model.
    """

    def __init__(self, errors: Sequence[Any], *, body: Any = None) -> None:
        """Initialize ResponseValidationError.

        Args:
            errors: Sequence of validation errors
            body: The response body that failed validation
        """
        super().__init__(errors)
        self.body = body

    def __str__(self) -> str:
        message = f"{len(self._errors)} validation error(s):\n"
        for err in self._errors:
            message += f"  {err}\n"
        return message


# HTTP 4xx Client Error Exceptions


class ClientException(HTTPException):
    """Base class for 4xx client errors."""

    status_code: int = 400


class BadRequest(ClientException):
    """400 Bad Request - Invalid request data."""

    status_code = 400


class Unauthorized(ClientException):
    """401 Unauthorized - Authentication required or failed."""

    status_code = 401


class Forbidden(ClientException):
    """403 Forbidden - Insufficient permissions."""

    status_code = 403


class NotFound(ClientException):
    """404 Not Found - Resource not found."""

    status_code = 404


class MethodNotAllowed(ClientException):
    """405 Method Not Allowed - HTTP method not supported for this endpoint."""

    status_code = 405


class NotAcceptable(ClientException):
    """406 Not Acceptable - Cannot produce response in requested format."""

    status_code = 406


class Conflict(ClientException):
    """409 Conflict - Request conflicts with current state."""

    status_code = 409


class Gone(ClientException):
    """410 Gone - Resource permanently deleted."""

    status_code = 410


class UnprocessableEntity(ClientException):
    """422 Unprocessable Entity - Semantic validation error."""

    status_code = 422


class TooManyRequests(ClientException):
    """429 Too Many Requests - Rate limit exceeded."""

    status_code = 429


# HTTP 5xx Server Error Exceptions


class RequestBodyTooLarge(ClientException):
    """``request.stream()`` read more bytes than ``BOLT_MAX_UPLOAD_SIZE``."""

    status_code = HTTPStatus.REQUEST_ENTITY_TOO_LARGE


class RequestBodyTimeout(ClientException):
    """``request.stream()`` got no bytes from the client for ``BOLT_BODY_STREAM_TIMEOUT`` seconds."""

    status_code = HTTPStatus.REQUEST_TIMEOUT


class ClientDisconnect(BoltException):
    """The request ended before ``request.stream()`` read the whole body.

    The client disconnected, or the handler sent its response and a task still read the body.
    """

    detail = "The request ended before the whole body was read."


class ServerException(HTTPException):
    """Base class for 5xx server errors."""

    status_code: int = 500


class InternalServerError(ServerException):
    """500 Internal Server Error - Unexpected server error."""

    status_code = 500


class NotImplemented(ServerException):
    """501 Not Implemented - Endpoint not implemented."""

    status_code = 501


class BadGateway(ServerException):
    """502 Bad Gateway - Invalid response from upstream server."""

    status_code = 502


class ServiceUnavailable(ServerException):
    """503 Service Unavailable - Server temporarily unavailable."""

    status_code = 503


class GatewayTimeout(ServerException):
    """504 Gateway Timeout - Upstream server timeout."""

    status_code = 504


class ResponseFileNotFound(FileNotFoundError):
    """The path of a ``FileResponse`` or a ``File`` names no regular file. Bolt answers 404.

    Only these responses raise it. A ``FileNotFoundError`` of handler code is
    a server fault, and Bolt answers 500.
    """


class ResponseFileNotAllowed(PermissionError):
    """The path of a ``FileResponse`` is outside ``BOLT_ALLOWED_FILE_PATHS``. Bolt answers 403.

    Only ``FileResponse`` raises it. A ``PermissionError`` of handler code, or a
    file in the allowed directories that the server cannot read, is a server
    fault, and Bolt answers 500.
    """


# Helper functions for better error messages


def parse_msgspec_decode_error(error: Exception, body_bytes: bytes) -> dict[str, Any]:
    """Parse msgspec.DecodeError to extract line/column information.

    Invalid UTF-8 in a JSON string also gives a ``json_invalid`` error.

    Args:
        error: The msgspec.DecodeError exception
        body_bytes: The JSON bytes that failed to parse

    Returns:
        Dict with error details including line/column information
    """
    if is_invalid_utf8(error):
        error = invalid_utf8_error(body_bytes)
    error_msg = str(error)

    # Try to extract byte position from error message
    # Format: "JSON is malformed: invalid character (byte 78)"
    match = re.search(r"byte (\d+)", error_msg)

    if match:
        byte_pos = int(match.group(1))

        # The position is in bytes. The column counts characters, so decode the bytes before it.
        before_error = body_bytes[:byte_pos]
        line_start = before_error.rfind(b"\n") + 1
        line_num = before_error.count(b"\n") + 1
        col_num = len(before_error[line_start:].decode("utf-8", errors="replace")) + 1  # 1-indexed
        error_line_content = body_bytes[line_start:].split(b"\n", 1)[0].decode("utf-8", errors="replace")

        # Build descriptive error message
        msg = f"Invalid JSON at line {line_num}, column {col_num}: {error_msg}"
        if error_line_content:
            msg += f"\n  {error_line_content}\n  {' ' * (col_num - 1)}^"

        return {
            "type": "json_invalid",
            "loc": ("body", line_num, col_num),
            "msg": msg,
            "input": body_bytes.decode("utf-8", errors="replace")[:200] if body_bytes else "",
            "ctx": {
                "line": line_num,
                "column": col_num,
                "byte_position": byte_pos,
                "error": error_msg,
            },
        }

    # Fallback if we can't parse the byte position
    return {
        "type": "json_invalid",
        "loc": ("body",),
        "msg": error_msg,
        "input": body_bytes.decode("utf-8", errors="replace")[:100] if body_bytes else "",
    }
