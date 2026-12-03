"""BoltAPI(error_formatter=...): one hook formats every error that the framework builds.

The errors come from the Rust core (guards, routing, parameter coercion, rate
limits, payload limits) and from Python (validation, HTTPException, unhandled
exceptions). Each test checks the HTTP response that a client gets.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Annotated
from uuid import UUID

import httpx
import msgspec
import pytest
from bolt_mcp import MCP, mount_mcp
from django.core.exceptions import DisallowedHost, PermissionDenied
from django.core.management.base import CommandError
from django.db.models import QuerySet
from django.urls import get_script_prefix
from django.utils.safestring import SafeString
from msgspec import Meta

from django_bolt import BoltAPI
from django_bolt.auth import AllowAny, IsAuthenticated, JWTAuthentication
from django_bolt.error_handlers import BoltError, problem_details
from django_bolt.exceptions import HTTPException, RequestValidationError, ResponseValidationError
from django_bolt.management.commands.runbolt import Command
from django_bolt.middleware import DjangoMiddleware, rate_limit, skip_middleware
from django_bolt.param_functions import Form
from django_bolt.responses import HTML, JSON, FileResponse, PlainText, Response
from django_bolt.serializers import Serializer
from django_bolt.testing import TestClient

from .test_exception_log_policy import _allow_file_paths
from .test_models import Article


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


class _AsyncFormatter:
    async def __call__(self, error: BoltError, request) -> JSON:
        return JSON({}, status_code=error.status)


async def _async_formatter(error: BoltError, request) -> JSON:
    return JSON({}, status_code=error.status)


def test_error_formatter_may_be_sync_or_async():
    """A formatter may be a sync or an async callable, or a partial of one."""
    for formatter, is_async in [
        (None, False),
        (_record, False),
        (_async_formatter, True),
        (_AsyncFormatter(), True),
        (functools.partial(_record), False),
        (functools.partial(_async_formatter), True),
        (functools.partial(_AsyncFormatter()), True),
    ]:
        assert BoltAPI(error_formatter=formatter)._error_formatter_is_async is is_async


async def _script_prefix_formatter(error: BoltError, _request) -> JSON:
    await asyncio.sleep(0)
    return JSON({"script_prefix": get_script_prefix()}, status_code=error.status)


def test_async_error_formatter_keeps_script_prefix_during_await():
    api = BoltAPI(error_formatter=_script_prefix_formatter)
    renderer = api._rust_error_renderer("/mounted/")
    parts = asyncio.run(renderer(404, "not_found", "Not Found", None, None, [], object(), None, None))

    assert json.loads(parts[2]) == {"script_prefix": "/mounted/"}


async def _async_record(error: BoltError, request) -> JSON:
    """The async form of ``_record``."""
    await asyncio.sleep(0)
    return _record(error, request)


def _wrapped_async_record(error: BoltError, request) -> JSON:
    """A sync wrapper can return an awaitable without being a coroutine function."""
    return _async_record(error, request)


class _SyncOnlyDjangoMiddleware:
    sync_capable = True
    async_capable = False

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)


def test_async_formatter_rejects_sync_only_django_middleware():
    with pytest.raises(ValueError, match="cannot be used with synchronous Django middleware"):
        BoltAPI(error_formatter=_async_record, middleware=[DjangoMiddleware(_SyncOnlyDjangoMiddleware)])


def test_mount_rejects_child_global_sync_middleware_with_parent_async_formatter():
    parent = _api_with_route("/parent", _async_record)
    child = BoltAPI(middleware=[DjangoMiddleware(_SyncOnlyDjangoMiddleware)])

    @child.get("/child")
    async def child_route() -> dict:
        return {}

    with pytest.raises(ValueError, match="cannot be used with synchronous Django middleware"):
        parent.mount("/v2", child)

    assert [route[1] for route in parent._routes] == ["/parent"]
    assert parent._error_formatter is _async_record


def test_mount_rejects_async_formatter_with_parent_global_middleware_without_routes():
    parent = BoltAPI(middleware=[DjangoMiddleware(_SyncOnlyDjangoMiddleware)])
    child = BoltAPI(error_formatter=_async_record)

    with pytest.raises(ValueError, match="cannot be used with synchronous Django middleware"):
        parent.mount("/v2", child)

    assert parent._routes == []
    assert parent._error_formatter is None
    assert parent._error_formatter_is_async is False


def test_mount_validation_failure_leaves_parent_unchanged():
    parent = BoltAPI(middleware=[DjangoMiddleware(_SyncOnlyDjangoMiddleware)])

    @parent.get("/parent")
    async def parent_route() -> dict:
        return {}

    child = _api_with_route("/child", _async_record)
    original_routes = list(parent._routes)
    original_handler_meta = dict(parent._handler_meta)
    original_handler_middleware = dict(parent._handler_middleware)

    with pytest.raises(ValueError, match="cannot be used with synchronous Django middleware"):
        parent.mount("/v2", child)

    assert parent._routes == original_routes
    assert parent._handler_meta == original_handler_meta
    assert parent._handler_middleware == original_handler_middleware
    assert parent._error_formatter is None
    assert parent._error_formatter_is_async is False


def test_sync_formatter_wrapper_can_return_an_awaitable():
    api = BoltAPI(error_formatter=_wrapped_async_record)

    @api.get("/boom")
    def boom() -> dict:
        raise HTTPException(404, "Not Found")

    assert next(iter(api._handler_middleware.values()))["can_sync_dispatch"] is True
    with TestClient(api) as client:
        response = client.get("/boom")

    assert response.status_code == 404
    assert response.json()["kind"] == "not_found"


@pytest.fixture
def async_recorded():
    with TestClient(_routes(BoltAPI(error_formatter=_async_record)), raise_server_exceptions=False) as client:
        yield client


# --- Errors that the Rust core builds with an async formatter ---------------


def test_async_formatter_formats_a_rust_404(async_recorded):
    response = async_recorded.get("/nowhere")
    assert response.status_code == 404
    data = response.json()
    assert (data["kind"], data["detail"], data["path"]) == ("not_found", "Not Found", "/nowhere")


def test_async_formatter_formats_a_422_with_structured_errors(async_recorded):
    response = async_recorded.get("/search?limit=abc")
    assert response.status_code == 422
    [error] = response.json()["errors"]
    assert error["loc"] == ["query", "limit"]


def test_async_formatter_formats_a_guard_401_and_keeps_its_challenge(async_recorded):
    response = async_recorded.get("/private")
    assert response.status_code == 401
    data = response.json()
    assert data["kind"] == "not_authenticated"
    assert response.headers["www-authenticate"] == "Bearer"


def test_async_formatter_formats_a_429_and_keeps_retry_after(async_recorded):
    assert async_recorded.get("/limited").status_code == 200
    response = async_recorded.get("/limited")
    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"
    assert response.headers["x-ratelimit-limit"] == "1"


# --- Errors that Python builds with an async formatter ----------------------


def test_async_formatter_formats_an_http_exception(async_recorded):
    response = async_recorded.get("/conflict")
    assert response.status_code == 409
    data = response.json()
    assert (data["kind"], data["detail"]) == ("conflict", "Already exists")
    assert data["extra"] == {"id": 3}
    assert response.headers["x-reason"] == "dup"


@pytest.mark.parametrize("path", ["/crash", "/crash-sync"])
def test_async_formatter_formats_an_unhandled_exception(async_recorded, path):
    response = async_recorded.get(path)
    assert response.status_code == 500
    assert response.json()["exception"] == "RuntimeError"


def test_typed_http_exception_body_skips_the_formatter_when_it_is_async():
    """A typed body is the response that the handler chose, and its route declares it."""
    api = BoltAPI(error_formatter=_async_formatter)

    @api.get("/typed", response_model={409: Conflict})
    async def typed():
        raise HTTPException(409, body=Conflict(code="dup"))

    with TestClient(api) as client:
        response = client.get("/typed")

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"code": "dup"}


async def _async_raising_formatter(_error: BoltError, _request) -> JSON:
    raise RuntimeError("boom")


async def _async_wrong_type_formatter(_error: BoltError, _request) -> JSON:
    return {"not": "a response"}


@pytest.mark.parametrize(
    ("formatter", "reason"),
    [
        pytest.param(_async_raising_formatter, "boom", id="raises"),
        pytest.param(_async_wrong_type_formatter, _RETURN_TYPES + "dict", id="wrong-type"),
    ],
)
def test_async_formatter_that_fails_logs_and_sends_the_default_error(formatter, reason, caplog):
    with (
        caplog.at_level(logging.ERROR, logger="django_bolt.error_handlers"),
        TestClient(_routes(BoltAPI(error_formatter=formatter))) as client,
    ):
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    failures = [record for record in caplog.records if "error_formatter failed" in record.getMessage()]
    assert [record.getMessage() for record in failures] == [
        "error_formatter failed for a 404 not_found error. Bolt sends the default response."
    ]
    assert str(failures[0].exc_info[1]) == reason


# --- The event loop of the worker stays live --------------------------------


async def _ticking_formatter(error: BoltError, request) -> JSON:
    """Wait for a task that the loop of the worker must run while this formatter awaits."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    async def tick():
        for _ in range(3):
            await asyncio.sleep(0)
        done.set_result(None)

    loop.create_task(tick())
    await done
    return _record(error, request)


def test_async_formatter_event_loop_stays_live():
    """The worker pumps its event loop while Rust awaits the async formatter.

    A GIL held across the await, or a loop that blocks the worker, would never
    run the tick task, and the request would not finish.
    """
    with TestClient(_routes(BoltAPI(error_formatter=_ticking_formatter))) as client:
        result = []
        failure = []

        def request():
            try:
                result.append(client.get("/nowhere"))
            except BaseException as exc:
                failure.append(exc)

        # A daemon thread cannot keep interpreter shutdown alive if the worker
        # loop stalls and the client request remains blocked.
        thread = threading.Thread(target=request, daemon=True)
        thread.start()
        thread.join(timeout=30)
        if thread.is_alive():
            pytest.fail("the event loop of the worker stopped while the async formatter awaited")
        if failure:
            raise failure[0]
        response = result[0]

    assert response.status_code == 404
    data = response.json()
    assert (data["kind"], data["detail"]) == ("not_found", "Not Found")


# --- An async formatter that awaits the network ------------------------------


@contextmanager
def _page_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<html><body>oops</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/page"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fetching_formatter(url: str):
    async def formatter(error: BoltError, _request) -> HTML:
        """Fetch an error page from the network, as a real async formatter does."""
        async with httpx.AsyncClient() as http:
            page = await http.get(url)
        return HTML(page.text, status_code=error.status)

    return formatter


@pytest.mark.skipif(sys.platform == "win32", reason="WorkerLoop does not watch file descriptors on Windows")
def test_async_formatter_can_await_the_network():
    """On Unix, the loop of the worker watches file descriptors. A connect then works.

    On Windows, a network await inside the loop of the worker cannot complete.
    The other async tests cover the await itself.
    """
    with _page_server() as url, TestClient(_routes(BoltAPI(error_formatter=_fetching_formatter(url)))) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert b"oops" in response.content


# --- Dispatch and mount flags ------------------------------------------------


def test_an_async_formatter_disables_the_sync_dispatch():
    def build(formatter):
        api = BoltAPI(error_formatter=formatter)

        @api.get("/plain")
        def plain() -> dict:
            return {}

        return api

    assert [meta["can_sync_dispatch"] for meta in build(_record)._handler_middleware.values()] == [True]
    assert [meta["can_sync_dispatch"] for meta in build(_async_record)._handler_middleware.values()] == [False]


def _api_with_sync_crash(path: str, formatter=None) -> BoltAPI:
    api = BoltAPI(error_formatter=formatter)

    @api.get(path)
    def view() -> dict:
        raise RuntimeError("boom")

    return api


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


def test_mount_with_an_async_formatter_formats_the_errors_of_both_apis():
    parent = _api_with_route("/a")
    parent.mount("/v2", _api_with_sync_crash("/b", _async_record))

    with TestClient(parent, raise_server_exceptions=False) as client:
        miss = client.get("/nowhere")
        crash = client.get("/v2/b")

    assert miss.status_code == 404
    assert miss.json()["kind"] == "not_found"
    assert crash.status_code == 500
    assert crash.json()["exception"] == "RuntimeError"


def test_merge_with_an_async_formatter_formats_sync_route_errors():
    merged = Command().merge_apis(
        [("a.api", _api_with_route("/a", _async_record)), ("b.api", _api_with_sync_crash("/b"))]
    )

    with TestClient(merged, raise_server_exceptions=False) as client:
        miss = client.get("/nowhere")
        crash = client.get("/b")

    assert miss.status_code == 404
    assert miss.json()["kind"] == "not_found"
    assert crash.status_code == 500
    assert crash.json()["exception"] == "RuntimeError"


def test_merge_rejects_async_formatter_with_sync_only_django_middleware():
    formatter_api = _api_with_route("/formatted", _async_record)
    middleware_api = BoltAPI(middleware=[DjangoMiddleware(_SyncOnlyDjangoMiddleware)])

    @middleware_api.get("/middleware")
    async def middleware_route() -> dict:
        return {}

    with pytest.raises(ValueError, match="cannot be used with synchronous Django middleware"):
        Command().merge_apis([("a.api", formatter_api), ("b.api", middleware_api)])


def test_merge_disables_lanes_for_sync_wrapped_awaitable_formatter():
    formatter_api = _api_with_route("/formatted", _wrapped_async_record)
    lane_api = BoltAPI(middleware=[DjangoMiddleware(_SyncOnlyDjangoMiddleware)])

    @lane_api.get("/lane")
    async def lane_route() -> dict:
        return {}

    sync_api = BoltAPI()

    @sync_api.get("/sync")
    def sync_route() -> dict:
        return {}

    assert next(iter(lane_api._handler_middleware.values()))["can_lane_dispatch"] is True
    merged = Command().merge_apis([("a.api", formatter_api), ("b.api", lane_api), ("c.api", sync_api)])

    assert all(not meta["can_lane_dispatch"] for meta in merged._handler_middleware.values())
    assert any(meta["can_sync_dispatch"] for meta in merged._handler_middleware.values())
