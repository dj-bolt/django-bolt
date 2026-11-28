"""The checks of each request head: the header limits and the Host header.

They apply to each route, also to a route that reads no header, and before
the handler runs.
"""

from __future__ import annotations

from typing import Annotated

import pytest
from django.core.exceptions import DisallowedHost
from django.test import override_settings

from django_bolt import BoltAPI, Request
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

ROUTES = ["/plain", "/plain-async", "/header", "/cookie", "/mounted/x"]


@pytest.fixture(scope="module")
def client():
    with override_settings(BOLT_MAX_HEADER_SIZE=100), TestClient(api) as test_client:
        yield test_client


@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize(
    "headers",
    [
        {"x-big": "x" * 101},
        {"x-big": "é".encode() * 51},
        {f"x-{index}": "1" for index in range(101)},
    ],
    ids=["too-large", "too-large-non-ascii", "too-many"],
)
def test_each_route_applies_the_header_limits(client, path, headers):
    """A route that reads no header gets the limits too. Before, only a route that read headers did."""
    response = client.get(path, headers=headers)
    assert response.status_code == 400


@pytest.mark.parametrize("path", ROUTES)
def test_a_header_value_of_the_limit_passes(client, path):
    headers = {"x-big": "x" * 100, **{f"x-{index}": "1" for index in range(90)}}
    assert client.get(path, headers=headers).status_code == 200


INVALID_HOSTS = [
    "user@example.com",
    "example.com/path",
    "example.com, other.example",
    "example.com:8o",
    "[::1",
    "[example.com]",
]


@pytest.mark.parametrize("path", [*ROUTES, "/nowhere"])
@pytest.mark.parametrize("value", INVALID_HOSTS)
def test_an_invalid_host_gets_400_on_each_path(client, path, value):
    """RFC 9112, section 3.2: a server must answer 400 to an invalid Host."""
    response = client.get(path, headers={"Host": value})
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
