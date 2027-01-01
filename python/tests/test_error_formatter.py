"""BoltAPI(error_formatter=...): one hook formats every error that the framework builds.

The errors come from the Rust core (guards, routing, parameter coercion, rate
limits, payload limits) and from Python (validation, HTTPException, unhandled
exceptions). Each test checks the HTTP response that a client gets.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import functools
import inspect
import logging
import threading
from dataclasses import dataclass
from http import HTTPStatus
from types import SimpleNamespace
from typing import Annotated
from uuid import UUID

import msgspec
import pytest
from bolt_mcp import MCP, mount_mcp
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import DisallowedHost, PermissionDenied
from django.core.management.base import CommandError
from django.db.models import QuerySet
from django.http import HttpRequest
from django.middleware.csrf import CsrfViewMiddleware
from django.urls import get_script_prefix
from django.utils.deprecation import MiddlewareMixin
from django.utils.safestring import SafeString
from msgspec import Meta

from django_bolt import BoltAPI, UploadFile, concurrency
from django_bolt.auth import AllowAny, APIKeyAuthentication, IsAuthenticated, JWTAuthentication
from django_bolt.concurrency import in_lane_mode
from django_bolt.error_handlers import BoltError, problem_details, render_core_error, render_core_error_async
from django_bolt.exceptions import HTTPException, RequestValidationError, ResponseValidationError
from django_bolt.management.commands.runbolt import Command
from django_bolt.middleware import DjangoMiddleware, DjangoMiddlewareStack, Middleware, rate_limit, skip_middleware
from django_bolt.param_functions import File, Form
from django_bolt.responses import HTML, JSON, FileResponse, PlainText, Response
from django_bolt.serializers import Serializer
from django_bolt.testing import TestClient

from .test_exception_log_policy import _allow_file_paths
from .test_models import Article
from .thread_pools import shutdown_closing_connections


class Body(Serializer):
    n: Annotated[int, Meta(ge=1)]


class Item(msgspec.Struct):
    id: int


def _record(error: BoltError, request) -> JSON:
    """Return every field of the error, so a test can check what the hook gets."""
    return JSON(
        {
            "status": error.status,
            "kind": error.kind,
            "detail": error.detail,
            "errors": error.errors,
            "headers": error.headers,
            "extra": error.extra,
            "exception": type(error.exception).__name__ if error.exception is not None else None,
            "method": request.method,
            "path": request.path,
            "probe": request.headers.get("x-probe"),
        },
        status_code=error.status,
    )


def _routes(api: BoltAPI) -> BoltAPI:
    @api.get("/items/{item_id}", guards=[AllowAny()])
    async def item(item_id: UUID) -> dict:
        return {}

    @api.get("/search", guards=[AllowAny()])
    async def search(limit: int) -> dict:
        return {}

    @api.get("/private", guards=[IsAuthenticated()])
    async def private() -> dict:
        return {}

    @api.get("/limited", guards=[AllowAny()])
    @rate_limit(rps=1, burst=1)
    async def limited() -> dict:
        return {}

    @api.post("/body", guards=[AllowAny()])
    async def body(body: Body) -> dict:
        return {}

    @api.post("/form", guards=[AllowAny()])
    async def form(age: Annotated[int, Form()]) -> dict:
        return {}

    @api.get("/conflict")
    async def conflict() -> dict:
        raise HTTPException(409, "Already exists", headers={"X-Reason": "dup"}, extra={"id": 3})

    @api.get("/conflict-sync")
    def conflict_sync() -> dict:
        raise HTTPException(409, "Already exists", extra={"id": 4})

    @api.get("/crash")
    async def crash() -> dict:
        raise RuntimeError("boom")

    @api.get("/crash-sync")
    def crash_sync() -> dict:
        raise RuntimeError("boom")

    @api.get("/bad-response")
    async def bad_response() -> Item:
        return {"id": "not-an-int"}

    return api


@pytest.fixture
def recorded():
    with TestClient(_routes(BoltAPI(error_formatter=_record)), raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def problems():
    with TestClient(_routes(BoltAPI(error_formatter=problem_details))) as client:
        yield client


# --- Errors that the Rust core builds -------------------------------------


def test_guard_401_reaches_the_formatter_with_its_challenge(recorded):
    response = recorded.get("/private", headers={"X-Probe": "p1"})
    assert response.status_code == 401
    data = response.json()
    assert data["kind"] == "not_authenticated"
    assert data["detail"] == "Authentication required"
    assert data["headers"] == {"www-authenticate": "Bearer"}
    assert data["method"] == "GET"
    assert data["path"] == "/private"
    assert data["probe"] == "p1"
    assert data["exception"] is None
    # The error headers stay on the response that the formatter returns.
    assert response.headers["www-authenticate"] == "Bearer"


def test_route_miss_404_reaches_the_formatter(recorded):
    response = recorded.get("/nowhere")
    assert response.status_code == 404
    data = response.json()
    assert (data["kind"], data["detail"], data["path"]) == ("not_found", "Not Found", "/nowhere")


def test_invalid_host_400_reaches_the_formatter(recorded):
    response = recorded.get("/conflict", headers={"Host": "user@example.com", "X-Probe": "p2"})
    assert response.status_code == 400
    data = response.json()
    assert (data["kind"], data["detail"], data["probe"]) == ("invalid_host", "Invalid Host header", "p2")
    assert data["exception"] is None


def test_path_coercion_422_gives_structured_errors(recorded):
    response = recorded.get("/items/not-a-uuid")
    assert response.status_code == 422
    data = response.json()
    assert data["kind"] == "validation"
    assert data["detail"] == "Request validation failed"
    [error] = data["errors"]
    assert error["loc"] == ["path", "item_id"]
    assert error["type"] == "validation_error"
    assert "UUID" in error["msg"]


def test_query_coercion_422_gives_structured_errors(recorded):
    response = recorded.get("/search?limit=abc")
    assert response.status_code == 422
    [error] = response.json()["errors"]
    assert error["loc"] == ["query", "limit"]


def test_form_coercion_422_gives_structured_errors(recorded):
    response = recorded.post("/form", data={"age": "old"})
    assert response.status_code == 422
    data = response.json()
    assert data["kind"] == "validation"
    # Rust coerces the form value, so no Python exception made this error.
    assert data["exception"] is None
    [error] = data["errors"]
    assert error["loc"] == ["body", "age"]


def test_rate_limit_429_keeps_retry_after(recorded):
    assert recorded.get("/limited").status_code == 200
    response = recorded.get("/limited")
    assert response.status_code == 429
    data = response.json()
    assert data["kind"] == "rate_limited"
    assert data["extra"] == {"retry_after": 1}
    assert data["headers"]["retry-after"] == "1"
    assert response.headers["retry-after"] == "1"
    assert response.headers["x-ratelimit-limit"] == "1"


def test_payload_too_large_413_reaches_the_formatter(settings):
    settings.BOLT_MAX_UPLOAD_SIZE = 16
    with TestClient(_routes(BoltAPI(error_formatter=_record))) as client:
        response = client.post("/body", content=b'{"n": 1' + b" " * 64 + b"}")
    assert response.status_code == 413
    assert response.json()["kind"] == "payload_too_large"


def test_header_too_large_431_reaches_the_formatter(settings):
    settings.BOLT_MAX_HEADER_SIZE = 16
    with TestClient(_routes(BoltAPI(error_formatter=_record))) as client:
        response = client.get("/nowhere", headers={"X-Big": "x" * 17, "X-Probe": "p3"})
    assert response.status_code == 431
    data = response.json()
    assert (data["kind"], data["detail"]) == ("header_too_large", "Header value too large (max 16 bytes)")
    assert (data["probe"], data["exception"]) == ("p3", None)


# --- Errors that Python builds -------------------------------------------


def test_body_validation_422_reaches_the_formatter(recorded):
    response = recorded.post("/body", json={"n": 0})
    assert response.status_code == 422
    data = response.json()
    assert data["kind"] == "validation"
    assert data["exception"] is not None
    [error] = data["errors"]
    assert error["loc"] == ["body", "n"]


def test_http_exception_reaches_the_formatter(recorded):
    response = recorded.get("/conflict")
    assert response.status_code == 409
    data = response.json()
    assert data["kind"] == "conflict"
    assert data["detail"] == "Already exists"
    assert data["extra"] == {"id": 3}
    assert data["exception"] == "HTTPException"
    assert response.headers["x-reason"] == "dup"


@pytest.mark.parametrize("path", ["/crash", "/crash-sync"])
def test_unhandled_exception_reaches_the_formatter(recorded, path, caplog):
    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"):
        response = recorded.get(path)
    assert response.status_code == 500
    data = response.json()
    assert data["kind"] == "internal_error"
    assert data["detail"] == "Internal Server Error"
    assert data["exception"] == "RuntimeError"
    # The formatter does not stop the log of the server error. The access log also names
    # the exception, so only the records of the error handlers count.
    logged = [record.getMessage() for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert logged == ["Internal Server Error: RuntimeError - boom"]


def test_suspicious_operation_400_reaches_the_formatter(settings, caplog):
    """DisallowedHost gives 400 and one security record, with a formatter as without one."""
    settings.ALLOWED_HOSTS = ["example.com"]
    api = BoltAPI(error_formatter=_record)

    @api.get("/absolute")
    async def absolute(request) -> dict:
        return {"uri": request.build_absolute_uri()}

    with caplog.at_level(logging.ERROR), TestClient(api) as client:
        response = client.get("/absolute", headers={"Host": "evil.example"})
    assert response.status_code == 400
    data = response.json()
    assert (data["kind"], data["detail"], data["exception"]) == ("bad_request", "Bad Request", "DisallowedHost")
    assert [record.name for record in caplog.records if record.levelno >= logging.ERROR] == [
        "django.security.DisallowedHost"
    ]


@pytest.mark.parametrize("formatter", [None, _record], ids=["default", "formatter"])
def test_suspicious_operation_security_record_has_the_message_the_exception_and_the_status(settings, caplog, formatter):
    """Django logs a SuspiciousOperation as an ERROR record with status_code 400. Bolt does the same."""
    settings.ALLOWED_HOSTS = ["example.com"]
    api = BoltAPI(error_formatter=formatter)

    @api.get("/absolute")
    async def absolute(request) -> dict:
        return {"uri": request.build_absolute_uri()}

    with caplog.at_level(logging.ERROR, logger="django.security.DisallowedHost"), TestClient(api) as client:
        response = client.get("/absolute", headers={"Host": "evil.example"})

    assert response.status_code == 400
    [record] = [record for record in caplog.records if record.name == "django.security.DisallowedHost"]
    assert record.levelno == logging.ERROR
    assert record.getMessage().startswith("Invalid HTTP_HOST header: 'evil.example'")
    assert record.status_code == 400
    assert isinstance(record.exc_info[1], DisallowedHost)


@pytest.mark.parametrize(("debug", "detail"), [(False, "Bad Request"), (True, "Invalid HTTP_HOST header")])
def test_suspicious_operation_detail_shows_the_message_only_in_debug_mode(settings, debug, detail):
    """The message of a SuspiciousOperation can name the input of the client. Production hides it."""
    settings.DEBUG = debug
    settings.ALLOWED_HOSTS = ["example.com"]
    api = BoltAPI()

    @api.get("/absolute")
    async def absolute(request) -> dict:
        return {"uri": request.build_absolute_uri()}

    with TestClient(api) as client:
        response = client.get("/absolute", headers={"Host": "evil.example"})

    assert response.status_code == 400
    assert response.json()["detail"].startswith(detail)


@pytest.mark.parametrize(("trusted_proxies", "port"), [([], "80"), (["127.0.0.1"], "443")])
def test_formatter_request_takes_the_scheme_from_a_trusted_proxy_only(settings, trusted_proxies, port):
    """The request of a Rust core error follows BOLT_TRUSTED_PROXIES, as a handler request does."""
    settings.BOLT_TRUSTED_PROXIES = trusted_proxies

    def formatter(error: BoltError, request) -> JSON:
        return JSON({"port": request.META["SERVER_PORT"]}, status_code=error.status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        response = client.get("/missing", headers={"Host": "example.com", "X-Forwarded-Proto": "https"})
    assert response.status_code == 404
    assert response.json() == {"port": port}


def test_response_validation_500_reaches_the_formatter(recorded, caplog, settings):
    # The formatter gets the field errors only when DEBUG is on.
    settings.DEBUG = True
    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"):
        response = recorded.get("/bad-response")
    assert response.status_code == 500
    data = response.json()
    assert data["kind"] == "response_validation"
    assert data["detail"] == "Response validation error"
    assert data["exception"] == "ResponseValidationError"
    [error] = data["errors"]
    assert error["loc"] == ["response", "id"]
    assert error["type"] == "validation_error"
    records = [record for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert len(records) == 1
    # The record is the one that Bolt writes without a formatter: the errors, and the exception.
    assert records[0].getMessage() == (
        f"Response Validation Error: Handler returned invalid response. Errors: {[error]}"
    )
    assert isinstance(records[0].exc_info[1], ResponseValidationError)


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, "bad_request"),
        (401, "not_authenticated"),
        (403, "forbidden"),
        (404, "not_found"),
        (405, "method_not_allowed"),
        (406, "not_acceptable"),
        (409, "conflict"),
        (410, "gone"),
        (413, "payload_too_large"),
        (422, "validation"),
        (431, "header_too_large"),
        (429, "rate_limited"),
        (500, "internal_error"),
        (501, "not_implemented"),
        (502, "bad_gateway"),
        (503, "service_unavailable"),
        (504, "gateway_timeout"),
        # A status with no name.
        (418, "http_error"),
    ],
)
def test_http_exception_gets_its_kind_from_its_status(status, kind):
    api = BoltAPI(error_formatter=_record)

    @api.get("/raise")
    async def raise_it() -> dict:
        raise HTTPException(status, "Short and stout")

    with TestClient(api) as client:
        response = client.get("/raise")

    assert response.status_code == status
    data = response.json()
    assert (data["kind"], data["detail"], data["errors"]) == (kind, "Short and stout", [])


@pytest.mark.parametrize(("message", "detail"), [("no access", "no access"), ("", "Permission denied")])
def test_permission_denied_reaches_the_formatter_as_forbidden(message, detail):
    api = BoltAPI(error_formatter=_record)

    @api.get("/denied")
    async def denied() -> dict:
        raise PermissionDenied(message)

    with TestClient(api) as client:
        response = client.get("/denied")

    assert response.status_code == 403
    data = response.json()
    assert (data["kind"], data["detail"], data["exception"]) == ("forbidden", detail, "PermissionDenied")
    assert (data["errors"], data["headers"], data["extra"]) == ([], {}, None)


def test_file_response_out_of_the_allowed_dirs_reaches_the_formatter_as_forbidden(settings, tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    _allow_file_paths(settings, public)
    api = BoltAPI(error_formatter=_record)

    @api.get("/outside")
    async def outside_file():
        return FileResponse(str(outside))

    with TestClient(api) as client:
        response = client.get("/outside")

    assert response.status_code == 403
    data = response.json()
    # The exception text has the path of the file. The detail for the client does not.
    assert (data["kind"], data["detail"], data["exception"]) == (
        "forbidden",
        "Permission denied",
        "ResponseFileNotAllowed",
    )
    assert str(tmp_path) not in response.text


def test_request_validation_error_of_a_handler_gives_each_error_a_location_under_body():
    api = BoltAPI(error_formatter=_record)

    @api.get("/invalid")
    async def invalid() -> dict:
        raise RequestValidationError(
            [{"loc": ["body", "a"], "msg": "m", "type": "t"}, "plain text", msgspec.ValidationError("Bad - at `$.x`")]
        )

    with TestClient(api) as client:
        response = client.get("/invalid")

    assert response.status_code == 422
    data = response.json()
    assert (data["kind"], data["detail"]) == ("validation", "Request validation failed")
    assert data["errors"] == [
        {"loc": ["body", "a"], "msg": "m", "type": "t"},
        {"loc": ["body"], "msg": "plain text", "type": "validation_error"},
        {"loc": ["body", "x"], "msg": "Bad", "type": "validation_error"},
    ]


def test_response_validation_error_of_a_handler_gives_each_error_a_location_under_response(settings):
    """A formatter gets the errors of a response validation error only in debug mode."""
    settings.DEBUG = True
    api = BoltAPI(error_formatter=_record)

    @api.get("/invalid")
    async def invalid() -> dict:
        raise ResponseValidationError(["plain text", msgspec.ValidationError("Bad - at `$.id`")])

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/invalid")

    assert response.status_code == 500
    data = response.json()
    assert data["kind"] == "response_validation"
    assert data["errors"] == [
        {"loc": ["response"], "msg": "plain text", "type": "validation_error"},
        {"loc": ["response", "id"], "msg": "Bad", "type": "validation_error"},
    ]


# --- The built-in RFC 9457 formatter ---------------------------------------


def test_problem_details_for_a_rust_error(problems):
    response = problems.get("/private")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json() == {
        "type": "about:blank",
        "title": "Unauthorized",
        "status": 401,
        "detail": "Authentication required",
        "instance": "/private",
    }


def test_problem_details_for_field_errors(problems):
    response = problems.get("/items/not-a-uuid")
    assert response.headers["content-type"] == "application/problem+json"
    data = response.json()
    assert data["status"] == 422
    # The RFC 9110 name. Python 3.12 calls it "Unprocessable Entity".
    assert data["title"] == "Unprocessable Content"
    assert data["errors"][0]["loc"] == ["path", "item_id"]


def test_problem_details_for_a_python_error(problems):
    response = problems.post("/body", json={"n": 0})
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["errors"][0]["loc"] == ["body", "n"]


def test_problem_details_keeps_extra_as_extension_members(problems):
    """RFC 9457 extension members: the extra data of the error, under the standard members."""
    conflict = problems.get("/conflict")
    problems.get("/limited")
    limited = problems.get("/limited")

    assert conflict.json()["id"] == 3
    assert conflict.json()["detail"] == "Already exists"
    assert limited.status_code == 429
    assert limited.json()["retry_after"] >= 1


@pytest.mark.parametrize(
    ("status", "extra", "title", "members"),
    [
        # A key of the extra data does not replace a standard member, and "errors" holds only field errors.
        pytest.param(
            409,
            {"type": "t", "title": "t", "status": 1, "detail": "d", "instance": "i", "errors": ["e"], "id": 3},
            "Conflict",
            {"id": 3},
            id="extra-with-standard-names",
        ),
        # Extra data that is not a dict has no keys, so it is the "extra" member.
        pytest.param(409, ["a", "b"], "Conflict", {"extra": ["a", "b"]}, id="extra-list"),
        # The RFC 9110 names. Python 3.12 has older names for these.
        pytest.param(413, None, "Content Too Large", {}, id="title-413"),
        pytest.param(414, None, "URI Too Long", {}, id="title-414"),
        pytest.param(416, None, "Range Not Satisfiable", {}, id="title-416"),
        # A status that has no name.
        pytest.param(499, None, "Error", {}, id="title-of-an-unknown-status"),
    ],
)
def test_problem_details_body_of_an_http_exception(status, extra, title, members):
    api = BoltAPI(error_formatter=problem_details)

    @api.get("/raise")
    async def raise_it() -> dict:
        raise HTTPException(status, "Not possible", extra=extra)

    with TestClient(api) as client:
        response = client.get("/raise")

    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": title,
        "status": status,
        "detail": "Not possible",
        "instance": "/raise",
        **members,
    }


# --- Formatter results ------------------------------------------------------


def test_formatter_header_wins_over_the_error_header():
    def formatter(error: BoltError, request) -> Response:
        return Response(
            {"kind": error.kind},
            status_code=error.status,
            headers={"WWW-Authenticate": 'Bearer realm="api"'},
            media_type="application/vnd.error+json",
        )

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        response = client.get("/private")
    assert response.status_code == 401
    assert response.headers["content-type"] == "application/vnd.error+json"
    assert response.headers.get_list("www-authenticate") == ['Bearer realm="api"']
    assert response.json() == {"kind": "not_authenticated"}


def test_formatter_can_return_plain_text():
    def formatter(error: BoltError, request) -> PlainText:
        return PlainText(f"{error.status} {error.kind}", status_code=error.status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")
    assert rust_error.text == "404 not_found"
    assert rust_error.headers["content-type"].startswith("text/plain")
    assert python_error.text == "409 conflict"


def test_formatter_can_return_html():
    def formatter(error: BoltError, request) -> HTML:
        return HTML(f"<p>{error.kind}</p>", status_code=error.status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")

    assert (rust_error.status_code, rust_error.text) == (404, "<p>not_found</p>")
    assert rust_error.headers["content-type"] == "text/html; charset=utf-8"
    assert (python_error.status_code, python_error.text) == (409, "<p>conflict</p>")
    assert python_error.headers["content-type"] == "text/html; charset=utf-8"


def test_formatter_content_type_header_replaces_the_content_type():
    def formatter(error: BoltError, request) -> JSON:
        return JSON({"kind": error.kind}, status_code=error.status, headers={"Content-Type": "application/vnd.x+json"})

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")

    assert rust_error.headers.get_list("content-type") == ["application/vnd.x+json"]
    assert python_error.headers.get_list("content-type") == ["application/vnd.x+json"]


def test_error_content_type_header_does_not_replace_the_content_type_of_the_formatter():
    api = BoltAPI(error_formatter=_record)

    @api.get("/typed-header")
    async def typed_header() -> dict:
        raise HTTPException(409, "Already exists", headers={"Content-Type": "text/plain", "X-Reason": "dup"})

    with TestClient(api) as client:
        response = client.get("/typed-header")

    assert response.headers.get_list("content-type") == ["application/json"]
    assert response.headers["x-reason"] == "dup"


@pytest.mark.parametrize("status", [400, 599])
def test_formatter_can_return_a_status_at_the_ends_of_the_error_range(status):
    def formatter(error: BoltError, request) -> JSON:
        return JSON({"kind": error.kind}, status_code=status)

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        assert client.get("/nowhere").status_code == status
        assert client.get("/conflict").status_code == status


def test_formatter_can_return_an_int_enum_status_and_a_str_subclass_header():
    def formatter(error: BoltError, request) -> JSON:
        return JSON(
            {"kind": error.kind},
            status_code=HTTPStatus(error.status),
            # A tab is valid in a header value.
            headers={"X-Kind": SafeString(error.kind), "X-Tab": "a\tb"},
        )

    with TestClient(_routes(BoltAPI(error_formatter=formatter))) as client:
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")

    assert (rust_error.status_code, rust_error.headers["x-kind"]) == (404, "not_found")
    assert (python_error.status_code, python_error.headers["x-kind"]) == (409, "conflict")
    assert (rust_error.headers["x-tab"], python_error.headers["x-tab"]) == ("a\tb", "a\tb")


def _formatter_with_a_cookie(error: BoltError, _request) -> JSON:
    response = JSON({}, status_code=error.status)
    response.set_cookie("session", "x")
    return response


_STATUS_RANGE = "error_formatter must return a status from 400 to 599, not "
_RETURN_TYPES = "error_formatter must return Response, JSON, PlainText or HTML, not "


@pytest.mark.parametrize(
    ("formatter", "reason"),
    [
        pytest.param(lambda _error, _request: 1 / 0, "division by zero", id="raises"),
        pytest.param(_formatter_with_a_cookie, "error_formatter cannot set cookies on an error response", id="cookie"),
        # A float is not a status, even when its value is 404.0.
        pytest.param(
            lambda error, _request: JSON({}, status_code=float(error.status)),
            _STATUS_RANGE + "404.0",
            id="float-status",
        ),
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=600), _STATUS_RANGE + "600", id="status-600"
        ),
        pytest.param(lambda _error, _request: {"not": "a response"}, _RETURN_TYPES + "dict", id="wrong-type"),
        # A header value must be a str. An int such as Retry-After: 30 is a common mistake.
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"Retry-After": 30}),
            "error_formatter returned a value that is not valid for the header 'Retry-After': 30",
            id="int-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\nb"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\nb'",
            id="newline-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"Bad Name": "x"}),
            "error_formatter returned a header name that is not valid: 'Bad Name'",
            id="bad-header-name",
        ),
        # A carriage return, a NUL or a DEL in a value can split or corrupt the response headers.
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\rb"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\rb'",
            id="carriage-return-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\x00b"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\x00b'",
            id="nul-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X-Detail": "a\x7fb"}),
            r"error_formatter returned a value that is not valid for the header 'X-Detail': 'a\x7fb'",
            id="del-header",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"": "x"}),
            "error_formatter returned a header name that is not valid: ''",
            id="empty-header-name",
        ),
        pytest.param(
            lambda error, _request: JSON({}, status_code=error.status, headers={"X:Name": "x"}),
            "error_formatter returned a header name that is not valid: 'X:Name'",
            id="colon-in-header-name",
        ),
        # A 204 or a 304 has no body. Its body bytes would break a keep-alive connection.
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=204), _STATUS_RANGE + "204", id="status-204"
        ),
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=302), _STATUS_RANGE + "302", id="status-302"
        ),
        pytest.param(
            lambda _error, _request: JSON({"kind": "x"}, status_code=1000), _STATUS_RANGE + "1000", id="status-1000"
        ),
    ],
)
def test_broken_formatter_logs_and_sends_the_default_error(formatter, reason, caplog):
    with (
        caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"),
        TestClient(_routes(BoltAPI(error_formatter=formatter))) as client,
    ):
        rust_error = client.get("/nowhere")
        python_error = client.get("/conflict")
    assert rust_error.status_code == 404
    assert rust_error.json() == {"detail": "Not Found"}
    assert python_error.status_code == 409
    assert python_error.json() == {"detail": "Already exists", "extra": {"id": 3}}
    failures = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert [record.getMessage() for record in failures] == [
        "error_formatter failed for a 404 not_found error. Bolt sends the default response.",
        "error_formatter failed for a 409 conflict error. Bolt sends the default response.",
    ]
    # logger.exception() adds the exception of the formatter to each record. The text tells the fix.
    assert str(failures[0].exc_info[1]) == reason


def test_file_response_errors_reach_the_formatter(tmp_path):
    """FileResponse checks its file when the handler makes it, and Rust opens the file again to send it.

    A file that is missing at the first check gives a Python error. A file
    that goes away before Rust opens it gives a Rust error. Both reach the
    formatter.
    """
    path = tmp_path / "report.txt"
    api = BoltAPI(error_formatter=_record)

    @api.get("/missing")
    async def missing():
        return FileResponse(str(tmp_path / "absent.txt"))

    @api.get("/gone")
    async def gone():
        path.write_text("data")
        response = FileResponse(str(path))
        path.unlink()
        return response

    with TestClient(api) as client:
        missing_response = client.get("/missing")
        gone_response = client.get("/gone")

    assert missing_response.status_code == 404
    assert missing_response.json()["kind"] == "not_found"
    # A subclass of FileNotFoundError, so only a FileResponse error gives a 404.
    assert missing_response.json()["exception"] == "ResponseFileNotFound"
    # The exception text has the path of the file. The detail for the client does not.
    assert missing_response.json()["detail"] == "File not found"
    assert gone_response.status_code == 404
    assert gone_response.headers["content-type"] == "application/json"
    assert gone_response.json()["kind"] == "not_found"
    assert gone_response.json()["exception"] is None


def test_skip_cors_route_keeps_its_skip_after_the_formatter(tmp_path):
    """The formatter does not see the internal skip marker, and the route still gets no CORS headers."""
    api = BoltAPI(error_formatter=_record)

    @api.get("/gone")
    @skip_middleware("cors")
    async def gone():
        path = tmp_path / "report.txt"
        path.write_text("data")
        response = FileResponse(str(path))
        path.unlink()
        return response

    with TestClient(api, use_http_layer=True, cors_allowed_origins=["https://example.com"]) as client:
        response = client.get("/gone", headers={"Origin": "https://example.com"})

    assert response.status_code == 404
    assert response.json()["headers"] == {}
    assert "access-control-allow-origin" not in response.headers


class Conflict(msgspec.Struct):
    code: str


def test_typed_http_exception_body_skips_the_formatter():
    """A typed body is the response that the handler chose, and its route declares it."""
    api = BoltAPI(error_formatter=problem_details)

    @api.get("/typed", response_model={409: Conflict})
    async def typed():
        raise HTTPException(409, body=Conflict(code="dup"))

    with TestClient(api) as client:
        response = client.get("/typed")

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"code": "dup"}


@pytest.mark.parametrize("handler_kind", ["async", "sync"])
def test_http_exception_below_400_skips_the_formatter(handler_kind, caplog):
    """A redirect is not an error. The formatter can return only a status from 400 to 599."""
    api = BoltAPI(error_formatter=problem_details)

    @api.get("/async")
    async def moved_async():
        raise HTTPException(307, "Moved", headers={"Location": "/new"})

    @api.get("/sync")
    def moved_sync():
        raise HTTPException(307, "Moved", headers={"Location": "/new"})

    with caplog.at_level(logging.ERROR, logger="django_bolt"), TestClient(api) as client:
        response = client.get(f"/{handler_kind}", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/new"
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": "Moved"}
    assert [record.getMessage() for record in caplog.records] == []


@pytest.mark.parametrize("formatter", [None, _record], ids=["default", "formatter"])
def test_http_exception_500_is_not_logged_as_a_server_error(formatter, caplog):
    """An HTTPException is a planned response. Bolt logs it with a formatter as without one."""
    api = BoltAPI(error_formatter=formatter)

    @api.get("/planned")
    async def planned():
        raise HTTPException(500, "planned outage")

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/planned")

    assert response.status_code == 500
    assert [record for record in caplog.records if record.name == "django_bolt.error_handlers"] == []


def test_rust_server_error_keeps_its_reason_in_the_log(tmp_path, caplog):
    """The formatter replaces the body that tells the reason of a Rust 500. The log keeps the reason."""
    path = tmp_path / "report.txt"
    api = BoltAPI(error_formatter=_record)

    @api.get("/swapped")
    async def swapped():
        path.write_text("data")
        response = FileResponse(str(path))
        # Rust opens a directory, and reading it fails.
        path.unlink()
        path.mkdir()
        return response

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/swapped")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    messages = [record.getMessage() for record in caplog.records if record.name == "django_bolt.error_handlers"]
    assert len(messages) == 1
    assert messages[0].startswith("Internal Server Error: Failed to read file:"), messages


class _Escapes(BaseException):
    """Not an Exception. ``_dispatch`` does not catch it, so it reaches Rust."""


def test_exception_that_reaches_rust_reaches_the_formatter(caplog):
    api = BoltAPI(error_formatter=_record)

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes("boom")

    with caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"), TestClient(api) as client:
        response = client.get("/escape")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["exception"] == "_Escapes"
    assert any(record.name == "django_bolt.error_handlers" for record in caplog.records)


def test_debug_body_of_an_exception_that_reaches_rust_escapes_control_characters(settings):
    """The DEBUG body holds the message. A control character in it stays valid JSON."""
    settings.DEBUG = True
    api = BoltAPI()
    message = "bell\x07 escape\x1b[31m nul\x00 form\x0c"

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes(message)

    with TestClient(api) as client:
        response = client.get("/escape")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == f"_Escapes: {message}"
    assert body["extra"]["exception"] == message
    assert message in body["extra"]["traceback"]


class ArchivedQuerySet(QuerySet):
    """Raise an HTTPException when the rows load."""

    def _fetch_all(self):
        raise HTTPException(410, "Archived")


def archived_articles():
    """Return a QuerySet from a helper, so that the sync dispatch defers it to the ORM pool."""
    return ArchivedQuerySet(model=Article)


@pytest.mark.parametrize("formatter", [None, _record], ids=["default", "formatter"])
def test_http_exception_from_a_queryset_on_the_orm_pool(formatter):
    """A sync handler gives a QuerySet, and its rows load on the ORM pool.

    An HTTPException that the rows raise there keeps its status.
    """
    api = BoltAPI(error_formatter=formatter)

    @api.get("/articles")
    def listing(request):
        return archived_articles()

    with TestClient(api) as client:
        response = client.get("/articles")

    assert response.status_code == 410, response.text
    if formatter is None:
        assert response.json() == {"detail": "Archived"}
    else:
        assert response.json()["kind"] == "gone"
        assert response.json()["exception"] == "HTTPException"


@pytest.mark.parametrize("parent_formatter", [None, _record], ids=["parent-without", "parent-same"])
def test_mount_keeps_the_formatter_of_the_mounted_api(parent_formatter):
    """The server has one formatter. The parent takes the formatter of the mounted API."""
    child = BoltAPI(error_formatter=_record)

    @child.get("/conflict")
    async def conflict() -> dict:
        raise HTTPException(409, "Already exists")

    parent = BoltAPI(error_formatter=parent_formatter)
    parent.mount("/v2", child)

    with TestClient(parent) as client:
        mounted = client.get("/v2/conflict")
        miss = client.get("/nowhere")

    assert mounted.status_code == 409
    assert mounted.json()["kind"] == "conflict"
    assert miss.status_code == 404
    assert miss.json()["kind"] == "not_found"


def test_mount_rejects_a_different_formatter():
    parent = BoltAPI(error_formatter=problem_details)

    @parent.get("/parent")
    async def parent_route() -> dict:
        return {}

    child = BoltAPI(error_formatter=_record)

    @child.get("/child")
    async def child_route() -> dict:
        return {}

    with pytest.raises(ValueError, match="error_formatter"):
        parent.mount("/v2", child)

    # The failed mount leaves the parent as it was.
    with TestClient(parent) as client:
        assert client.get("/parent").status_code == 200
        miss = client.get("/v2/child")

    assert miss.status_code == 404
    assert miss.headers["content-type"] == "application/problem+json"


async def _asgi_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"asgi"})


def test_mount_that_fails_late_keeps_the_formatter_of_the_parent():
    """A duplicate ASGI prefix fails after the routes are copied. The parent keeps its formatter."""
    parent = BoltAPI()
    parent.mount_asgi("/v2/legacy", _asgi_app)
    child = BoltAPI(error_formatter=_record)
    child.mount_asgi("/legacy", _asgi_app)

    with pytest.raises(ValueError, match="Duplicate ASGI mount prefix"):
        parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/nowhere")

    assert response.json() == {"detail": "Not Found"}


def _raising_asgi_app(scope, receive, send):
    """An ASGI app that raises when Bolt calls it."""
    raise RuntimeError("boom")


def _mount_raising_asgi_app(api: BoltAPI) -> tuple[str, str]:
    api.mount_asgi("/legacy", _raising_asgi_app)
    return "GET", "/legacy/page"


def _mount_guarded_mcp(api: BoltAPI) -> tuple[str, str]:
    mcp = MCP("formatter-test", "1.0")

    @mcp.tool
    async def add(a: int, b: int) -> dict:
        return {"sum": a + b}

    mount_mcp(api, mcp, auth=[JWTAuthentication(secret="formatter-test-secret-0123456789")], guards=[IsAuthenticated()])
    return "POST", "/mcp"


@pytest.mark.parametrize("mount", [_mount_raising_asgi_app, _mount_guarded_mcp], ids=["asgi-raises", "mcp-guard"])
def test_formatter_does_not_change_the_errors_of_a_mount(mount):
    """An ASGI or an MCP mount keeps its own error responses."""
    responses = []
    for formatter in (None, _record):
        api = BoltAPI(error_formatter=formatter)
        method, path = mount(api)
        with TestClient(api) as client:
            responses.append(client.request(method, path, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}))

    default, formatted = responses
    assert default.status_code >= 400
    assert (formatted.status_code, formatted.headers["content-type"], formatted.content) == (
        default.status_code,
        default.headers["content-type"],
        default.content,
    )


def test_without_formatter_the_errors_keep_the_detail_shape():
    with TestClient(_routes(BoltAPI())) as client:
        assert client.get("/private").json() == {"detail": "Authentication required"}
        assert client.get("/nowhere").json() == {"detail": "Not Found"}
        assert client.get("/conflict").json() == {"detail": "Already exists", "extra": {"id": 3}}


def test_error_formatter_must_be_callable():
    with pytest.raises(TypeError, match="error_formatter"):
        BoltAPI(error_formatter="problem_details")


# --- An async formatter ------------------------------------------------------

_seen: contextvars.ContextVar[str] = contextvars.ContextVar("seen", default="unset")
# The thread of each call of ``_async_record``, and whether that thread ran a request as a lane.
_formatter_threads: list[tuple[int, bool]] = []


async def _async_record(error: BoltError, request) -> JSON:
    """An async formatter with no await. It ends in one step."""
    _formatter_threads.append((threading.get_ident(), in_lane_mode()))
    return _record(error, request)


async def _suspending_record(error: BoltError, request) -> JSON:
    """An async formatter that gives control to the event loop."""
    await asyncio.sleep(0)
    await asyncio.sleep(0.001)
    return _record(error, request)


async def _orm_record(error: BoltError, request) -> JSON:
    """An async formatter that reads the database."""
    count = await Article.objects.acount()
    response = _record(error, request)
    response.headers["x-articles"] = str(count)
    return response


class _AsyncFormatter:
    async def __call__(self, error: BoltError, request) -> JSON:
        await asyncio.sleep(0)
        return _record(error, request)


def _marked_formatter(error: BoltError, request):
    return _suspending_record(error, request)


inspect.markcoroutinefunction(_marked_formatter)


async def _labelled_record(label: str, error: BoltError, request) -> JSON:
    response = _record(error, request)
    response.headers["x-label"] = label
    return response


_ASYNC_FORMS = {
    "function": _async_record,
    "suspends": _suspending_record,
    "instance": _AsyncFormatter(),
    "marked": _marked_formatter,
    "partial": functools.partial(_labelled_record, "one"),
}


@pytest.fixture(params=["function", "suspends"])
def async_recorded(request):
    with TestClient(_routes(BoltAPI(error_formatter=_ASYNC_FORMS[request.param])), raise_server_exceptions=False) as c:
        yield c


@pytest.mark.parametrize("form", sorted(_ASYNC_FORMS))
def test_each_form_of_an_async_formatter_formats_python_and_rust_errors(form):
    with TestClient(_routes(BoltAPI(error_formatter=_ASYNC_FORMS[form]))) as client:
        conflict = client.get("/conflict")
        missing = client.get("/nowhere")

    assert conflict.status_code == 409
    assert conflict.json()["kind"] == "conflict"
    assert conflict.json()["detail"] == "Already exists"
    assert missing.status_code == 404
    assert missing.json()["kind"] == "not_found"
    if form == "partial":
        assert conflict.headers["x-label"] == "one"
        assert missing.headers["x-label"] == "one"


def test_async_formatter_formats_an_http_exception_of_a_sync_and_an_async_route(async_recorded):
    assert async_recorded.get("/conflict").json()["kind"] == "conflict"
    sync_conflict = async_recorded.get("/conflict-sync")
    assert sync_conflict.status_code == 409
    assert sync_conflict.json()["extra"] == {"id": 4}
    assert sync_conflict.json()["exception"] == "HTTPException"


@pytest.mark.parametrize("path", ["/crash", "/crash-sync"])
def test_async_formatter_formats_an_unhandled_exception(async_recorded, path, caplog):
    with caplog.at_level(logging.ERROR, logger="django_bolt"):
        response = async_recorded.get(path)

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["exception"] == "RuntimeError"
    assert "boom" not in response.text


def test_async_formatter_formats_the_errors_of_the_rust_core(async_recorded):
    missing = async_recorded.get("/nowhere", headers={"x-probe": "p"})
    assert (missing.status_code, missing.json()["kind"]) == (404, "not_found")
    assert missing.json()["probe"] == "p"
    assert missing.json()["path"] == "/nowhere"

    wrong_method = async_recorded.post("/conflict")
    assert (wrong_method.status_code, wrong_method.json()["kind"]) == (405, "method_not_allowed")

    invalid = async_recorded.get("/items/not-a-uuid")
    assert (invalid.status_code, invalid.json()["kind"]) == (422, "validation")
    assert invalid.json()["errors"][0]["loc"] == ["path", "item_id"]

    private = async_recorded.get("/private")
    assert (private.status_code, private.json()["kind"]) == (401, "not_authenticated")
    assert private.headers["www-authenticate"] == "Bearer"

    assert async_recorded.get("/limited").status_code == 200
    limited = async_recorded.get("/limited")
    assert (limited.status_code, limited.json()["kind"]) == (429, "rate_limited")
    assert limited.headers["retry-after"] == str(limited.json()["extra"]["retry_after"])


@pytest.mark.parametrize(
    ("headers", "status", "kind"),
    [({"Host": "user@example.com"}, 400, "invalid_host"), ({"X-Big": "x" * 33}, 431, "header_too_large")],
    ids=["invalid-host", "header-too-large"],
)
@pytest.mark.parametrize("form", ["function", "suspends"])
def test_async_formatter_formats_a_request_that_the_entry_checks_refuse(settings, form, headers, status, kind):
    """The entry checks answer before routing. The answer waits for a formatter that suspends."""
    settings.BOLT_MAX_HEADER_SIZE = 32
    with TestClient(_routes(BoltAPI(error_formatter=_ASYNC_FORMS[form]))) as client:
        response = client.get("/conflict", headers={**headers, "X-Probe": "p4"})
        assert client.get("/search?limit=1").json() == {}

    assert response.status_code == status
    data = response.json()
    assert (data["kind"], data["status"], data["path"]) == (kind, status, "/conflict")
    assert (data["probe"], data["exception"]) == ("p4", None)


def test_async_formatter_that_fails_on_a_refused_request_sends_the_default_error(caplog):
    api = _routes(BoltAPI(error_formatter=_async_raises_late))

    with TestClient(api) as client, caplog.at_level(logging.ERROR, logger="django_bolt"):
        response = client.get("/conflict", headers={"Host": "user@example.com"})

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid Host header"}
    records = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert len(records) == 1
    assert "formatter bug" in str(records[0].exc_info[1])


@pytest.mark.parametrize("form", ["function", "suspends"])
def test_async_formatter_formats_an_exception_that_reaches_rust(form, caplog):
    api = BoltAPI(error_formatter=_ASYNC_FORMS[form])

    @api.get("/escape")
    def escape() -> dict:
        raise _Escapes("out")

    with TestClient(api, raise_server_exceptions=False) as client, caplog.at_level(logging.ERROR):
        response = client.get("/escape")

    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["exception"] == "_Escapes"


def test_typed_http_exception_body_skips_an_async_formatter():
    api = BoltAPI(error_formatter=_suspending_record)

    @api.get("/typed")
    async def typed():
        raise HTTPException(409, body=Conflict(code="taken"))

    @api.get("/typed-sync")
    def typed_sync():
        raise HTTPException(409, body=Conflict(code="taken"))

    with TestClient(api) as client:
        assert client.get("/typed").json() == {"code": "taken"}
        assert client.get("/typed-sync").json() == {"code": "taken"}


# --- An async formatter that suspends, on each dispatch path ------------------


class _TenantMiddleware(MiddlewareMixin):
    """A sync Django middleware. It keeps the tenant in a thread-local, as django-tenants does."""

    def process_request(self, request):
        _tenant.name = "acme"
        _seen.set("in-middleware")

    def process_response(self, request, response):
        response["X-Tenant"] = getattr(_tenant, "name", "lost")
        response["X-Status-Seen"] = str(response.status_code)
        _tenant.name = None
        return response


_tenant = threading.local()

_KEY_AUTH = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]


def _dispatch_api(formatter, middleware=None) -> BoltAPI:
    """An API with a route for each dispatch path: async, sync, and sync with a QuerySet."""
    api = BoltAPI(error_formatter=formatter, middleware=middleware or [])

    @api.get("/ok")
    def ok(request):
        return {"ok": True}

    @api.get("/ok-async")
    async def ok_async(request):
        return {"ok": True}

    @api.get("/async")
    async def async_route(request):
        await asyncio.sleep(0)
        raise HTTPException(409, "Taken")

    @api.get("/trivial")
    async def trivial_route(request):
        raise HTTPException(409, "Taken")

    @api.get("/sync")
    def sync_route(request):
        raise HTTPException(409, "Taken")

    @api.get("/sync-crash")
    def sync_crash(request):
        raise RuntimeError("boom")

    @api.get("/private", auth=_KEY_AUTH, guards=[IsAuthenticated()])
    def private(request):
        return {"ok": True}

    return api


_MIDDLEWARE_LAYOUTS = {
    "wrapper": lambda: [DjangoMiddleware(_TenantMiddleware)],
    "stack": lambda: [DjangoMiddlewareStack([_TenantMiddleware])],
}


def _flags(api: BoltAPI) -> dict[str, tuple[bool, bool]]:
    """The compiled dispatch flags of each route: (can_sync_dispatch, can_lane_dispatch)."""
    return {
        f"{method} {path}": (
            api._handler_middleware[handler_id]["can_sync_dispatch"],
            api._handler_middleware[handler_id]["can_lane_dispatch"],
        )
        for method, path, handler_id, _ in api._routes
    }


@pytest.mark.parametrize("layout", [None, "wrapper", "stack"])
def test_a_formatter_does_not_change_the_dispatch_of_a_route(layout):
    def make(formatter):
        return _dispatch_api(formatter, _MIDDLEWARE_LAYOUTS[layout]() if layout else None)

    without = _flags(make(None))

    assert _flags(make(_record)) == without
    assert _flags(make(_async_record)) == without
    assert _flags(make(_suspending_record)) == without
    assert _flags(make(_marked_formatter)) == without
    # The routes of this API use each dispatch path, so the check is not empty.
    if layout is None:
        assert without["GET /sync"] == (True, False)
        assert without["GET /async"] == (False, False)
    else:
        assert without["GET /sync"] == (False, True)
        assert without["GET /async"] == (False, False)


def test_a_formatter_does_not_change_the_dispatch_of_a_mounted_or_a_merged_route():
    def child(formatter):
        return _dispatch_api(formatter)

    def mounted(formatter):
        parent = BoltAPI()
        parent.mount("/child", child(formatter))
        return _flags(parent)

    def merged(formatter):
        return _flags(Command().merge_apis([("a.api", child(formatter)), ("b.api", _api_with_route("/b"))]))

    assert mounted(_suspending_record) == mounted(_record) == mounted(None)
    assert merged(_suspending_record) == merged(_record) == merged(None)


@pytest.mark.parametrize("path", ["/async", "/trivial", "/sync"])
def test_a_formatter_that_suspends_formats_the_error_of_each_dispatch_path(path):
    with TestClient(_dispatch_api(_suspending_record), raise_server_exceptions=False) as client:
        response = client.get(path)
        crash = client.get("/sync-crash") if path == "/sync" else None
        assert client.get("/ok").json() == {"ok": True}

    assert response.status_code == 409
    assert response.json()["detail"] == "Taken"
    assert response.json()["exception"] == "HTTPException"
    if crash is not None:
        assert crash.status_code == 500
        assert crash.json()["kind"] == "internal_error"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("path", ["/async", "/sync", "/nowhere", "/private"])
def test_a_formatter_that_reads_the_database_formats_the_error_of_each_dispatch_path(path):
    Article.objects.create(title="a", content="c", author="x")

    with TestClient(_dispatch_api(_orm_record)) as client:
        response = client.get(path)

    assert response.status_code in (401, 404, 409)
    assert response.headers["x-articles"] == "1"
    assert response.json()["status"] == response.status_code


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("formatter", [_suspending_record, _orm_record], ids=["sleep", "orm"])
@pytest.mark.parametrize("layout", ["wrapper", "stack"])
@pytest.mark.parametrize(
    ("path", "status"),
    [("/sync", 409), ("/sync-crash", 500), ("/async", 409), ("/private", 401), ("/nowhere", 404)],
)
def test_a_formatter_that_suspends_behind_sync_django_middleware(formatter, layout, path, status):
    """A sync route runs on a request lane. The lane waits for the formatter, and the middleware gets the response."""
    Article.objects.create(title="a", content="c", author="x")

    with TestClient(_dispatch_api(formatter, _MIDDLEWARE_LAYOUTS[layout]()), raise_server_exceptions=False) as client:
        response = client.get(path)
        again = client.get(path)
        assert client.get("/ok").json() == {"ok": True}

    for answer in (response, again):
        assert answer.status_code == status, answer.text
        assert answer.json()["status"] == status
        # process_response got the formatted response, on the thread of process_request.
        assert answer.headers["x-status-seen"] == str(status)
        assert answer.headers["x-tenant"] == "acme"
        if formatter is _orm_record:
            assert answer.headers["x-articles"] == "1"


@pytest.mark.parametrize("layout", ["wrapper", "stack"])
def test_an_async_formatter_with_no_await_runs_on_the_lane_of_the_request(layout):
    """Such a formatter ends in one step, so it needs no event loop and no other thread."""
    handler_threads = []
    api = BoltAPI(error_formatter=_async_record, middleware=_MIDDLEWARE_LAYOUTS[layout]())

    @api.get("/sync")
    def sync_route(request):
        handler_threads.append((threading.get_ident(), in_lane_mode()))
        raise HTTPException(409, "Taken")

    _formatter_threads.clear()
    with TestClient(api) as client:
        response = client.get("/sync")

    assert response.status_code == 409
    assert response.json()["kind"] == "conflict"
    assert handler_threads[0][1] is True
    assert _formatter_threads == handler_threads


def test_an_async_formatter_with_no_await_runs_on_the_thread_of_a_sync_route():
    handler_threads = []
    api = BoltAPI(error_formatter=_async_record)

    @api.get("/sync")
    def sync_route(request):
        handler_threads.append((threading.get_ident(), in_lane_mode()))
        raise HTTPException(409, "Taken")

    _formatter_threads.clear()
    with TestClient(api) as client:
        assert client.get("/sync").status_code == 409

    assert handler_threads[0][1] is False
    assert _formatter_threads == handler_threads


async def _context_formatter(error: BoltError, request) -> JSON:
    before = _seen.get()
    await asyncio.sleep(0)
    return JSON({"before": before, "after": _seen.get()}, status_code=error.status)


@pytest.mark.parametrize("layout", [None, "wrapper"])
@pytest.mark.parametrize("path", ["/async", "/sync"])
def test_the_context_variables_of_the_request_are_visible_in_an_async_formatter(layout, path):
    api = BoltAPI(error_formatter=_context_formatter, middleware=_MIDDLEWARE_LAYOUTS[layout]() if layout else [])

    @api.get("/async")
    async def async_route(request):
        _seen.set("in-handler")
        await asyncio.sleep(0)
        raise HTTPException(409, "Taken")

    @api.get("/sync")
    def sync_route(request):
        _seen.set("in-handler")
        raise HTTPException(409, "Taken")

    with TestClient(api) as client:
        first = client.get(path)
        second = client.get("/nowhere")

    assert first.json() == {"before": "in-handler", "after": "in-handler"}
    assert second.json()["before"] == second.json()["after"]
    if (layout, path) != (None, "/sync"):
        # A request with a task or a lane of its own has its own context.
        assert second.json()["before"] in ("unset", "in-middleware")


async def _prefix_formatter(error: BoltError, request) -> JSON:
    before = get_script_prefix()
    await asyncio.sleep(0)
    return JSON({"before": before, "after": get_script_prefix()}, status_code=error.status)


@pytest.mark.parametrize("layout", [None, "wrapper"])
@pytest.mark.parametrize("path", ["/async", "/sync", "/nowhere", "/private"])
def test_an_async_formatter_keeps_the_script_prefix(settings, layout, path):
    settings.FORCE_SCRIPT_NAME = "/prefix"
    api = _dispatch_api(_prefix_formatter, _MIDDLEWARE_LAYOUTS[layout]() if layout else None)

    with TestClient(api) as client:
        response = client.get(path)

    assert response.json() == {"before": "/prefix/", "after": "/prefix/"}


def _returns_a_coroutine(error: BoltError, request):
    return _async_record(error, request)


@pytest.mark.parametrize("path", ["/sync", "/async", "/nowhere"])
def test_a_plain_function_that_returns_a_coroutine_gives_the_default_response(path, caplog):
    """Bolt reads the kind of the formatter one time. It does not look for a coroutine on each error."""
    with (
        TestClient(_dispatch_api(_returns_a_coroutine)) as client,
        caplog.at_level(logging.ERROR, logger="django_bolt"),
    ):
        response = client.get(path)

    assert response.json() == {"detail": "Not Found" if path == "/nowhere" else "Taken"}
    records = [record for record in caplog.records if "error_formatter" in record.getMessage()]
    assert len(records) == 1
    assert "inspect.markcoroutinefunction" in str(records[0].exc_info[1])


async def _async_raises(error: BoltError, request) -> JSON:
    raise ValueError("formatter bug")


async def _async_raises_late(error: BoltError, request) -> JSON:
    await asyncio.sleep(0)
    raise ValueError("formatter bug")


async def _async_wrong_type(error: BoltError, request):
    await asyncio.sleep(0)
    return {"not": "a response"}


@pytest.mark.parametrize(
    ("formatter", "reason"),
    [
        (_async_raises, "formatter bug"),
        (_async_raises_late, "formatter bug"),
        (_async_wrong_type, "must return Response"),
    ],
    ids=["raises", "raises-late", "wrong-type"],
)
@pytest.mark.parametrize("layout", [None, "wrapper"])
@pytest.mark.parametrize("path", ["/sync", "/async", "/nowhere", "/private"])
def test_an_async_formatter_that_fails_logs_and_sends_the_default_error(formatter, reason, layout, path, caplog):
    api = _dispatch_api(formatter, _MIDDLEWARE_LAYOUTS[layout]() if layout else None)

    with TestClient(api) as client, caplog.at_level(logging.ERROR, logger="django_bolt"):
        response = client.get(path)

    detail = {"/nowhere": "Not Found", "/private": "Authentication required"}.get(path, "Taken")
    assert response.json() == {"detail": detail}
    records = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert len(records) == 1
    assert reason in str(records[0].exc_info[1])


def test_mount_with_an_async_formatter_formats_the_errors_of_both_apis():
    parent = BoltAPI()

    @parent.get("/parent")
    def parent_route(request):
        raise HTTPException(409, "Parent")

    parent.mount("/child", _dispatch_api(_suspending_record))

    with TestClient(parent) as client:
        assert client.get("/parent").json()["detail"] == "Parent"
        assert client.get("/parent").json()["kind"] == "conflict"
        assert client.get("/child/sync").json()["kind"] == "conflict"
        assert client.get("/child/async").json()["kind"] == "conflict"
        assert client.get("/nowhere").json()["kind"] == "not_found"


def test_merge_with_an_async_formatter_formats_the_errors_of_each_api():
    merged = Command().merge_apis(
        [("a.api", _dispatch_api(None)), ("b.api", _api_with_route("/b", _suspending_record))]
    )

    with TestClient(merged) as client:
        assert client.get("/sync").json()["kind"] == "conflict"
        assert client.get("/async").json()["kind"] == "conflict"
        assert client.get("/nowhere").json()["kind"] == "not_found"


# --- runbolt merges the APIs of a project -----------------------------------


def _api_with_route(path: str, formatter=None) -> BoltAPI:
    api = BoltAPI(error_formatter=formatter)

    @api.get(path)
    async def view() -> dict:
        return {}

    return api


def test_merge_keeps_the_one_formatter_of_the_project():
    merged = Command().merge_apis([("a.api", _api_with_route("/a", problem_details)), ("b.api", _api_with_route("/b"))])

    with TestClient(merged) as client:
        response = client.get("/nowhere")

    assert response.headers["content-type"] == "application/problem+json"


@dataclass
class _TypedProblems:
    """A formatter with its own settings. A dataclass with ``eq=True`` cannot be hashed."""

    type_base: str

    def __call__(self, error: BoltError, request) -> JSON:
        return JSON({"type": f"{self.type_base}/{error.kind}"}, status_code=error.status)

    def format(self, error: BoltError, request) -> JSON:
        return self(error, request)


_PROBLEMS = _TypedProblems("https://errors.example")


@pytest.mark.parametrize(
    "first,second",
    [
        (_TypedProblems("https://errors.example"), _TypedProblems("https://errors.example")),
        # Each attribute access makes a new bound method. The two are equal, not identical.
        (_PROBLEMS.format, _PROBLEMS.format),
    ],
    ids=["unhashable-equal", "bound-method"],
)
def test_merge_accepts_equal_formatters(first, second):
    merged = Command().merge_apis([("a.api", _api_with_route("/a", first)), ("b.api", _api_with_route("/b", second))])

    with TestClient(merged) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.json() == {"type": "https://errors.example/not_found"}


def test_mount_accepts_an_equal_formatter():
    parent = _api_with_route("/a", _PROBLEMS.format)
    parent.mount("/v2", _api_with_route("/b", _PROBLEMS.format))

    with TestClient(parent) as client:
        assert client.get("/v2/b").status_code == 200
        assert client.get("/nowhere").json() == {"type": "https://errors.example/not_found"}


def test_merge_rejects_two_different_formatters():
    with pytest.raises(CommandError, match="error_formatter"):
        Command().merge_apis(
            [
                ("a.api", _api_with_route("/a", problem_details)),
                ("b.api", _api_with_route("/b", _record)),
            ]
        )


_read_uploads: list[UploadFile] = []


def _read_upload_sync(error: BoltError, request) -> JSON:
    upload = request.state["_upload_files"][0]
    _read_uploads.append(upload)
    upload.raw_file.seek(0)
    return JSON({"upload": upload.raw_file.read().decode()}, status_code=error.status)


async def _read_upload_after_a_suspend(error: BoltError, request) -> JSON:
    await asyncio.sleep(0)
    upload = request.state["_upload_files"][0]
    _read_uploads.append(upload)
    await upload.seek(0)
    return JSON({"upload": (await upload.read()).decode()}, status_code=error.status)


@pytest.mark.parametrize("formatter", [_read_upload_sync, _read_upload_after_a_suspend])
@pytest.mark.parametrize("path", ["/sync", "/sync-crash", "/async"])
def test_a_formatter_reads_the_upload_of_the_request(formatter, path):
    """The uploads stay open for the formatter, and Bolt closes them after it."""
    _read_uploads.clear()
    api = BoltAPI(error_formatter=formatter)

    @api.post("/sync")
    def sync_route(file: Annotated[UploadFile, File()]):
        raise HTTPException(409, "Taken")

    @api.post("/sync-crash")
    def sync_crash(file: Annotated[UploadFile, File()]):
        raise RuntimeError("boom")

    @api.post("/async")
    async def async_route(file: Annotated[UploadFile, File()]):
        await asyncio.sleep(0)
        raise HTTPException(409, "Taken")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.post(path, files={"file": ("a.txt", b"12345678", "text/plain")})

    assert response.status_code == (500 if path == "/sync-crash" else 409)
    assert response.json() == {"upload": "12345678"}
    assert [upload.raw_file.closed for upload in _read_uploads] == [True]


def test_a_rust_404_formatter_gets_the_request_of_the_chain(settings):
    """The formatter of an answer of Rust gets the Bolt request that the middleware processed."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    # The Bolt request of the chain, not a Django request: the contract of a
    # formatter does not change. Its state has what the middleware synced.
    assert not isinstance(seen[0], HttpRequest)
    assert seen[0].state.get("session") is not None
    assert response.json() == {"session": {}}


def test_a_rust_404_formatter_gets_the_request_of_a_wrapper_chain(settings):
    """The same for a single DjangoMiddleware wrapper."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddleware(SessionMiddleware)],
        error_formatter=formatter,
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert not isinstance(seen[0], HttpRequest)
    assert seen[0].state.get("session") is not None


def test_a_guard_rejection_formatter_gets_the_request_of_the_chain(settings):
    """A 401 of a guard runs the route chain: the formatter gets its request."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request)
        return JSON({"has_session": request.state.get("session") is not None}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )
    key_auth = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]

    @api.get("/private", auth=key_auth, guards=[IsAuthenticated()])
    async def private():
        return {}

    with TestClient(api) as client:
        response = client.get("/private")

    assert response.status_code == 401
    assert response.json() == {"has_session": True}


def test_a_suspending_rust_404_formatter_gets_the_request_of_the_chain(settings):
    """A formatter that suspends gets the same processed request."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        await asyncio.sleep(0)
        seen.append(request)
        return JSON({"session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert not isinstance(seen[0], HttpRequest)
    assert seen[0].state.get("session") is not None
    assert response.json() == {"session": {}}


def test_each_rust_404_formatter_gets_the_request_of_its_own_chain(settings):
    """The request of one chain does not leak into the format of the next request."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    async def formatter(error, request):
        seen.append(request.state.get("tag"))
        return JSON({"tag": request.state.get("tag")}, status_code=error.status)

    api = BoltAPI(
        middleware=[_TagStateMiddleware, DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api) as client:
        first = client.get("/nope", headers={"x-tag": "one"})
        second = client.get("/nope", headers={"x-tag": "two"})

    assert first.json() == {"tag": "one"}
    assert second.json() == {"tag": "two"}
    assert seen == ["one", "two"]


def test_a_failing_rust_404_formatter_sends_the_default_answer(settings):
    """A formatter that raises keeps the default answer, and the next request is unaffected."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    calls = []

    async def formatter(error, request):
        calls.append(request.state.get("session") is not None)
        if len(calls) == 1:
            raise RuntimeError("broken formatter")
        return JSON({"ok": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        first = client.get("/nope")
        second = client.get("/nope")

    assert first.status_code == 404
    assert second.status_code == 404
    assert second.json() == {"ok": True}
    assert calls == [True, True]


def test_a_sync_guard_rejection_formatter_runs_on_the_event_loop(settings):
    """A formatter that never suspends is sync code: it runs inline, as the
    handler-error path does, so it must not wait on the shared pool."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    def formatter(error, request):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        seen.append((request, on_loop))
        return JSON({"has_session": request.state.get("session") is not None}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )
    key_auth = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]

    @api.get("/private", auth=key_auth, guards=[IsAuthenticated()])
    async def private():
        return {}

    with TestClient(api) as client:
        response = client.get("/private")

    assert response.status_code == 401
    assert response.json() == {"has_session": True}
    assert not isinstance(seen[0][0], HttpRequest)
    # An async route runs on the event loop. The sync formatter runs inline there.
    assert seen[0][1] is True


def test_a_formatter_cannot_set_the_content_length(settings):
    """Bolt drops a length that the formatter sets: it would not match the body."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

    def formatter(error, request):
        return JSON({"hello": "world"}, status_code=error.status, headers={"content-length": "0"})

    api = BoltAPI(error_formatter=formatter)

    with TestClient(api) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"hello": "world"}
    assert int(response.headers["content-length"]) == len(response.content)


def test_an_exception_content_length_is_not_sent(settings):
    """The error headers cannot bring back a length that the body does not match."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

    def formatter(error, request):
        return Response(b"new", status_code=404, headers={"content-length": "3"}, media_type="text/plain")

    api = BoltAPI(error_formatter=formatter)

    @api.get("/x")
    def x():
        raise HTTPException(404, headers={"content-length": "99", "www-authenticate": "Bearer"})

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/x")

    assert response.status_code == 404
    assert response.content == b"new"
    assert int(response.headers["content-length"]) == 3
    # An ordinary error header still goes out.
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("is_async", [False, True])
def test_a_formatter_header_that_is_not_utf8_sends_the_default_answer(settings, is_async):
    """A lone surrogate cannot become a header value: the answer is the default 404, not a 500."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

    def answer(error):
        return JSON({"hello": "world"}, status_code=error.status, headers={"x-bad": "\ud800"})

    if is_async:

        async def formatter(error, request):
            return answer(error)

    else:

        def formatter(error, request):
            return answer(error)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


class _TagStateMiddleware(Middleware):
    """Set a state key on the request from its header, as a normal Bolt middleware does."""

    async def process_request(self, request):
        request.state["tag"] = request.headers.get("x-tag")
        return await self.get_response(request)


def test_a_rust_404_formatter_gets_the_request_of_a_bolt_middleware_chain(settings):
    """A chain without Django middleware gives the formatter the same request too."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

    def formatter(error, request):
        return JSON({"tag": request.state.get("tag")}, status_code=error.status)

    api = BoltAPI(middleware=[_TagStateMiddleware], error_formatter=formatter)

    with TestClient(api) as client:
        response = client.get("/nope", headers={"x-tag": "one"})

    assert response.status_code == 404
    assert response.json() == {"tag": "one"}


def test_a_rust_404_formatter_that_raises_base_exception_sends_the_default_answer(settings):
    """A formatter that raises SystemExit cannot turn the 404 into a 500."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    seen = []

    def formatter(error, request):
        seen.append(request.state.get("session") is not None)
        raise SystemExit(1)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert seen == [True]


def test_a_rust_404_formatter_that_raises_cancelled_error_sends_the_default_answer(settings):
    """A CancelledError that the formatter raises itself is a failure, not a cancellation."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

    async def formatter(error, request):
        raise asyncio.CancelledError()

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nope")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("formatter_kind", ["sync", "async"])
def test_rust_answer_uses_middleware_created_state(settings, formatter_kind):
    """The formatter reads values created by Django middleware."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    marker = object()
    seen = []
    chain_requests = []
    chain_arguments = []

    class Capture(Middleware):
        async def process_request(self, request):
            chain_requests.append(request)
            if request._rust_answer is not None:
                chain_arguments.append(request._rust_answer[1])
            return await self.get_response(request)

    class Populate(MiddlewareMixin):
        def process_request(self, request):
            request.tenant_marker = marker
            request.display_label = "created by middleware"
            request.user = SimpleNamespace(is_authenticated=True, username="middleware-user")
            request.session["locale"] = "middleware-locale"

    def record(request):
        seen.append((request is chain_requests[0], request.state["tenant_marker"] is marker))
        return {
            "label": request.state["display_label"],
            "user": request.user.username,
            "authenticated": request.user.is_authenticated,
            "locale": request.session["locale"],
        }

    if formatter_kind == "async":

        async def formatter(error, request):
            await asyncio.sleep(0)
            return JSON(record(request), status_code=error.status)
    else:

        def formatter(error, request):
            return JSON(record(request), status_code=error.status)

    api = BoltAPI(
        middleware=[Capture, DjangoMiddlewareStack([SessionMiddleware, Populate])],
        error_formatter=formatter,
    )

    @api.get("/ok")
    def ok():
        return {"ok": True}

    with TestClient(api) as client:
        response = client.get("/missing")
        success = client.get("/ok")

    assert response.status_code == 404
    assert response.json() == {
        "label": "created by middleware",
        "user": "middleware-user",
        "authenticated": True,
        "locale": "middleware-locale",
    }
    assert seen == [(True, True)]
    assert len(chain_arguments) == 1
    assert len(chain_arguments[0]) == 8
    assert all(value is not chain_requests[0] for value in chain_arguments[0])
    assert success.json() == {"ok": True}


def test_a_rust_404_formatter_writes_the_session_and_it_persists(settings):
    """A formatter that writes the session on a route miss persists it to the response."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"

    async def formatter(error, request):
        request.session["written"] = "by-formatter"
        return JSON({"session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    @api.get("/echo")
    async def echo(request):
        return JSON({"session": dict(request.session)})

    with TestClient(api) as client:
        missing = client.get("/nope")
        assert missing.status_code == 404
        assert missing.json()["session"]["written"] == "by-formatter"
        echoed = client.get("/echo")
        assert echoed.json()["session"]["written"] == "by-formatter"


def test_a_csrf_rejection_of_an_unsafe_route_miss_does_not_reach_the_formatter(settings):
    """An unsafe route miss is a 404: CSRF's process_view does not run for an unmatched route.

    Limitation: because the formatter runs on this 404, a formatter that writes
    the session is not CSRF-protected on an unmatched unsafe route. This matches
    Django, and the default formatter writes no session.
    """
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    calls = []

    async def formatter(error, request):
        calls.append(error.status)
        request.session["written"] = "by-formatter"
        return JSON({"session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, CsrfViewMiddleware])],
        error_formatter=formatter,
    )

    @api.get("/echo")
    async def echo(request):
        return JSON({"session": dict(request.session)})

    with TestClient(api) as client:
        # No CSRF token and an unsafe method: Django does not run CSRF for a route
        # that does not match, so the answer is the 404 and the formatter runs.
        response = client.post("/nope", data={"a": "1"})
        assert response.status_code == 404
        assert calls == [404]
        assert response.json()["session"]["written"] == "by-formatter"
        # The formatter's write is not protected by CSRF on this path; it persists.
        assert client.get("/echo").json()["session"]["written"] == "by-formatter"


def test_a_rust_404_formatter_writes_the_session_when_csrf_passes(settings):
    """With a valid CSRF token the formatter runs and its session write persists."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    secret = "abcdefghijklmnopqrstuvwxyz012345"
    calls = []

    async def formatter(error, request):
        calls.append(error.status)
        request.session["written"] = "by-formatter"
        return JSON({"session": dict(request.session)}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware, CsrfViewMiddleware])],
        error_formatter=formatter,
    )

    @api.get("/echo")
    async def echo(request):
        return JSON({"session": dict(request.session)})

    with TestClient(api) as client:
        response = client.post(
            "/nope",
            data={"csrfmiddlewaretoken": secret, "a": "1"},
            headers={"Cookie": f"csrftoken={secret}"},
        )
        assert response.status_code == 404
        assert calls == [404]
        assert response.json()["session"]["written"] == "by-formatter"
        echoed = client.get("/echo")
        assert echoed.json()["session"]["written"] == "by-formatter"


def test_cancelling_a_rust_answer_formatter_propagates():
    async def scenario():
        started = asyncio.Event()

        async def formatter(error, request):
            started.set()
            await asyncio.Event().wait()

        api = BoltAPI(error_formatter=formatter)
        arguments = (404, "not_found", "Not Found", None, None, [], None, None)
        task = asyncio.create_task(api._format_rust_answer(None, arguments, object()))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


@pytest.mark.parametrize("is_async", [False, True])
def test_core_formatter_keeps_positional_request_without_override(is_async):
    request = object()
    seen = []

    def formatter(error, actual):
        seen.append(actual)
        return JSON({"ok": True}, status_code=error.status)

    async def async_formatter(error, actual):
        await asyncio.sleep(0)
        return formatter(error, actual)

    arguments = (404, "not_found", "Not Found", None, None, [], request, None, None)
    if is_async:
        parts = asyncio.run(render_core_error_async(async_formatter, arguments))
    else:
        parts = render_core_error(formatter, *arguments)

    assert parts[0] == 404
    assert seen == [request]


@pytest.mark.parametrize("route_kind", ["sync", "async"])
def test_rust_answer_sync_formatter_does_not_wait_for_default_pool(monkeypatch, route_kind):
    occupied = threading.Event()
    release = threading.Event()
    seen = []
    pool_thread = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(concurrency, "_default_executor", pool)

    def occupy():
        pool_thread.append(threading.get_ident())
        occupied.set()
        release.wait(20)

    def formatter(error, request):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        seen.append((threading.get_ident(), on_loop))
        return JSON({"formatted": True}, status_code=error.status)

    api = BoltAPI(middleware=[_TagStateMiddleware], error_formatter=formatter)
    if route_kind == "sync":

        @api.get("/ok")
        def ok():
            return {}
    else:

        @api.get("/ok")
        async def ok():
            return {}

    try:
        pool.submit(occupy)
        assert occupied.wait(5)
        with TestClient(api) as client, concurrent.futures.ThreadPoolExecutor(max_workers=1) as callers:
            future = callers.submit(client.get, "/missing")
            try:
                response = future.result(timeout=5)
                assert response.json() == {"formatted": True}
                # The formatter must not run on the occupied default-pool worker,
                # which is what would block it behind a slow sync handler.
                assert seen[0][0] != pool_thread[0]
                assert seen[0][1] in (True, False)
            finally:
                release.set()
    finally:
        release.set()
        shutdown_closing_connections(pool)


@pytest.mark.parametrize("is_async", [False, True])
def test_non_chained_rust_answer_keeps_connection_fields(is_async):
    def result(request):
        return {
            "method": request.method,
            "path": request.path,
            "full_path": request.get_full_path(),
            "header": request.headers["x-example"],
            "host": request.META["SERVER_NAME"],
            "remote": request.META["REMOTE_ADDR"],
            "scheme": request.scheme,
        }

    if is_async:

        async def formatter(error, request):
            await asyncio.sleep(0)
            return JSON(result(request), status_code=error.status)
    else:

        def formatter(error, request):
            return JSON(result(request), status_code=error.status)

    with TestClient(BoltAPI(error_formatter=formatter)) as client:
        response = client.get("/missing?x=one", headers={"host": "example.test:8443", "x-example": "value"})

    assert response.status_code == 404
    data = response.json()
    assert data == {
        "method": "GET",
        "path": "/missing",
        "full_path": "/missing?x=one",
        "header": "value",
        "host": "example.test",
        "remote": data["remote"],
        "scheme": "http",
    }
    assert data["remote"]


@pytest.mark.parametrize("route_kind", ["sync", "async"])
def test_rust_answer_sync_formatter_stays_on_django_lane(settings, route_kind):
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    local = threading.local()

    class MarkLane(MiddlewareMixin):
        def process_request(self, request):
            local.thread = threading.get_ident()

    def formatter(error, request):
        return JSON(
            {
                "lane": in_lane_mode(),
                "same_thread": getattr(local, "thread", None) == threading.get_ident(),
            },
            status_code=error.status,
        )

    api = BoltAPI(middleware=[DjangoMiddlewareStack([MarkLane])], error_formatter=formatter, include_in_schema=False)

    if route_kind == "sync":

        @api.get("/private", auth=_KEY_AUTH, guards=[IsAuthenticated()])
        def private():
            return {}
    else:

        @api.get("/private", auth=_KEY_AUTH, guards=[IsAuthenticated()])
        async def private():
            return {}

    with TestClient(api) as client:
        response = client.get("/private")

    assert response.status_code == 401
    data = response.json()
    # A sync route runs the inline formatter on its request lane. An async route
    # runs it on the event loop, not on a lane, because it never suspends.
    assert data["lane"] is (route_kind == "sync")
    if route_kind == "sync":
        assert data["same_thread"] is True


def test_cancelling_async_rust_formatter_propagates():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def formatter(error, request):
            started.set()
            try:
                await release.wait()
                return JSON({}, status_code=error.status)
            finally:
                finished.set()

        api = BoltAPI(error_formatter=formatter)
        arguments = (404, "not_found", "Not Found", None, None, [], None, None)
        task = asyncio.create_task(api._format_rust_answer(None, arguments, object()))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await asyncio.wait_for(finished.wait(), 5)

    asyncio.run(scenario())


def test_sync_rust_formatter_runs_inline_on_the_loop():
    """Option A: a sync formatter for a chained rust answer on an async route
    runs inline on the event loop, not on a lane and not on the shared pool."""
    seen = {}

    def formatter(error, request):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        seen["in_lane"] = in_lane_mode()
        return JSON({"ok": True}, status_code=error.status)

    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([SessionMiddleware])],
        error_formatter=formatter,
    )

    @api.get(
        "/private",
        auth=[APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")],
        guards=[IsAuthenticated()],
    )
    async def private():
        return {}

    with TestClient(api) as client:
        response = client.get("/private")

    assert response.status_code == 401
    assert seen == {"on_loop": True, "in_lane": False}
