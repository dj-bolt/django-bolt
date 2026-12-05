"""The checks of each request head: the header limits and the Host header.

They apply to each path, also to a route that reads no header and to a
path with no route, before routing. ``DJANGO_BOLT_MAX_PARAM_LENGTH`` applies
only to the header and cookie values that a handler declares.
"""

from __future__ import annotations

from typing import Annotated

import msgspec
import pytest
from django.core.exceptions import DisallowedHost
from django.test import override_settings

from django_bolt import BoltAPI, Request
from django_bolt.auth import APIKeyAuthentication, IsAuthenticated
from django_bolt.param_functions import Cookie, Header
from django_bolt.testing import TestClient

api = BoltAPI()


@api.get("/plain")
def plain():
    return {"ok": True}


@api.get("/plain-async")
async def plain_async():
    return {"ok": True}


@api.get("/header")
def header(x_tag: Annotated[str, Header()] = "none"):
    return {"x_tag": x_tag}


@api.get("/cookie")
def cookie(session: Annotated[str, Cookie()] = "none"):
    return {"session": session}


class TagHeaders(msgspec.Struct):
    x_tag: str = "none"
    x_count: int = 0


@api.get("/header-model")
def header_model(tags: Annotated[TagHeaders, Header()]):
    return {"x_tag": tags.x_tag, "x_count": tags.x_count}


@api.get("/header-list")
def header_list(x_tag: Annotated[list[str] | None, Header()] = None):
    return {"x_tag": [len(item) for item in x_tag or []]}


@api.get("/raw-headers")
def raw_headers(request: Request):
    return {"x_big": len(request.headers.get("x-big", ""))}


@api.get("/cookie-and-request")
def cookie_and_request(request: Request, session: Annotated[str, Cookie()] = "none"):
    return {"session": len(session), "big": len(request.cookies.get("big", ""))}


@api.get("/api-key", auth=[APIKeyAuthentication(api_keys={"k" * 9000})], guards=[IsAuthenticated()])
def api_key(x_tag: Annotated[str, Header()] = "none"):
    return {"x_tag": x_tag}


@api.get("/host")
def host(request: Request):
    try:
        return {"host": request.build_absolute_uri("/")}
    except DisallowedHost:
        return {"host": None}


async def mounted_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"mounted"})


api.mount_asgi("/mounted", mounted_app)

ROUTES = ["/plain", "/plain-async", "/header", "/cookie", "/mounted/x", "/nowhere"]


@pytest.fixture
def client():
    # Function scope: the module client of the default must not see this setting.
    with override_settings(BOLT_MAX_HEADER_SIZE=100), TestClient(api) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def default_client():
    with TestClient(api) as test_client:
        yield test_client


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize(
    "headers",
    [{"x-big": "x" * 101}, {"x-big": "é".encode() * 51}],
    ids=["too-large", "too-large-non-ascii"],
)
def test_bolt_max_header_size_gives_431_on_each_path(client, path, headers):
    """With the setting, each path gets the limit before routing: routes, mounts and 404s.

    RFC 6585, section 5: 431 Request Header Fields Too Large. The limit counts
    the bytes of a value that is not ASCII too.
    """
    response = client.get(path, headers=headers)
    assert response.status_code == 431
    assert response.json() == {"detail": "Header value too large (max 100 bytes)"}


@pytest.mark.parametrize("path", ROUTES)
def test_a_header_value_of_the_limit_passes(client, path):
    headers = {"x-big": "x" * 100, **{f"x-{index}": "1" for index in range(90)}}
    assert client.get(path, headers=headers).status_code != 431


@pytest.mark.parametrize("path", ROUTES)
def test_the_default_has_no_header_size_limit_of_bolt(default_client, path):
    """Without the setting, a value of 9 KB passes. The old default of 8192 bytes refused it.

    A route that declares a header parameter does not check the headers that it does not declare.
    """
    response = default_client.get(path, headers={"x-big": "x" * 9000})
    assert response.status_code == {"/nowhere": 404}.get(path, 200)


TOO_LONG = "Parameter too long: 8193 bytes (max 8192 bytes)"


@pytest.mark.parametrize(
    ("path", "headers", "detail"),
    [
        ("/header", {"x-tag": "x" * 8193}, f"Header 'x-tag': {TOO_LONG}"),
        ("/header-model", {"x-tag": "x" * 8193}, f"Header 'x-tag': {TOO_LONG}"),
        ("/header-model", {"x-count": "1" * 8193}, f"Header 'x-count': {TOO_LONG}"),
        ("/header-list", {"x-tag": "x" * 8193}, f"Header 'x-tag': {TOO_LONG}"),
        ("/cookie", {"cookie": f"session={'x' * 8193}"}, f"Cookie 'session': {TOO_LONG}"),
        ("/cookie-and-request", {"cookie": f"session={'x' * 8193}"}, f"Cookie 'session': {TOO_LONG}"),
    ],
)
def test_max_param_length_applies_to_a_declared_header_or_cookie(default_client, path, headers, detail):
    response = default_client.get(path, headers=headers)
    assert response.status_code == 422
    assert response.json() == {"detail": detail}


@pytest.mark.parametrize(
    ("path", "headers", "expected"),
    [
        ("/header", {"x-big": "x" * 9000, "x-tag": "a"}, {"x_tag": "a"}),
        ("/header-model", {"x-big": "x" * 9000, "x-count": "2"}, {"x_tag": "none", "x_count": 2}),
        ("/header-list", {"x-big": "x" * 9000, "x-tag": "ab"}, {"x_tag": [2]}),
        # A handler that reads request.headers declares no header parameter.
        ("/raw-headers", {"x-big": "x" * 9000}, {"x_big": 9000}),
        ("/cookie", {"cookie": f"big={'x' * 9000}; session=ok"}, {"session": "ok"}),
        ("/cookie-and-request", {"cookie": f"big={'x' * 9000}; session=ok"}, {"session": 2, "big": 9000}),
        # Rust reads the API key. The handler does not declare it.
        ("/api-key", {"x-api-key": "k" * 9000, "x-tag": "a"}, {"x_tag": "a"}),
    ],
)
def test_max_param_length_does_not_apply_to_an_undeclared_header_or_cookie(default_client, path, headers, expected):
    response = default_client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == expected


def test_max_param_length_checks_the_last_line_of_a_repeated_declared_header(default_client):
    """A repeated header keeps its last line, also for a list parameter. The limit checks that value only."""
    big_last = [("x-tag", "ab"), ("x-tag", "x" * 8193)]
    response = default_client.get("/header-list", headers=big_last)
    assert response.status_code == 422
    assert response.json() == {"detail": f"Header 'x-tag': {TOO_LONG}"}
    big_first = [("x-tag", "x" * 8193), ("x-tag", "ab")]
    assert default_client.get("/header-list", headers=big_first).json() == {"x_tag": [2]}


def _head_size(client, path: str, headers: dict[str, str]) -> int:
    """The bytes of the HTTP/1.1 head that a real client sends for this request."""
    request = client.build_request("GET", path, headers=headers)
    lines = sum(len(name) + len(value) + 4 for name, value in request.headers.raw)
    return len(f"GET {path} HTTP/1.1\r\n") + lines + 2


@pytest.mark.parametrize("path", ROUTES)
def test_the_test_client_refuses_more_than_96_headers_as_actix_http_does(default_client, path):
    """actix-http answers 431 with no body to a head of more than 96 headers. TestClient does the same."""
    count = len(default_client.build_request("GET", path).headers)
    at_cap = {f"x-{index}": "1" for index in range(96 - count)}
    over_cap = {f"x-{index}": "1" for index in range(97 - count)}
    assert default_client.get(path, headers=at_cap).status_code != 431
    response = default_client.get(path, headers=over_cap)
    assert (response.status_code, response.content) == (431, b"")


@pytest.mark.parametrize("path", ROUTES)
def test_the_test_client_refuses_a_head_over_128_kib_as_actix_http_does(default_client, path):
    """actix-http answers 431 with no body to a head over 128 KiB. TestClient counts the same bytes."""
    padding = 131_072 - _head_size(default_client, path, {"x-big": ""})
    at_cap = {"x-big": "x" * padding}
    assert _head_size(default_client, path, at_cap) == 131_072
    assert default_client.get(path, headers=at_cap).status_code != 431
    response = default_client.get(path, headers={"x-big": "x" * (padding + 1)})
    assert (response.status_code, response.content) == (431, b"")


INVALID_HOSTS = [
    "user@example.com",
    "example.com/path",
    "example.com, other.example",
    "example.com:8o",
    "[::1",
    "[example.com]",
]


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize("value", INVALID_HOSTS)
def test_an_invalid_host_gets_400_on_each_path(client, path, value):
    """RFC 9112, section 3.2: a server must answer 400 to an invalid Host."""
    response = client.get(path, headers={"Host": value})
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid Host header"}


@pytest.mark.parametrize("values", [("good.example", "user@evil.example"), ("user@evil.example", "good.example")])
def test_two_host_values_get_400(client, values):
    """HTTP/2 has no limit of one Host. Django reads the last value, so each value must be valid."""
    response = client.get("/plain", headers=[("Host", value) for value in values])
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid Host header"}


@pytest.mark.parametrize(
    "value",
    ["example.com", "example.com:8080", "my_service:8000", "127.0.0.1", "[::1]:8000", "xn--bcher-kva.example"],
)
def test_a_valid_host_passes(client, value):
    assert client.get("/plain", headers={"Host": value}).status_code == 200


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("example.com", "http://example.com/"),
        ("example.com:8080", "http://example.com:8080/"),
        ("evil.example", None),
    ],
)
def test_allowed_hosts_still_applies_to_a_valid_host(value, expected):
    """A valid Host reaches the handler. ``build_absolute_uri()`` still checks ``ALLOWED_HOSTS``."""
    with override_settings(ALLOWED_HOSTS=["example.com"]), TestClient(api) as client:
        response = client.get("/host", headers={"Host": value})
    assert response.status_code == 200
    assert response.json() == {"host": expected}
