"""``request.stream()`` in process: each kind of handler, and the refused registrations."""

from __future__ import annotations

import hashlib
from typing import Annotated

import msgspec
import pytest

from django_bolt import BoltAPI, Depends, Request
from django_bolt.middleware import LoggingMiddleware
from django_bolt.param_functions import Form
from django_bolt.testing import TestClient

from .integration.apps.body_stream import api, hash_async

BODY = bytes(range(256)) * 1024
FORM = {"content-type": "application/x-www-form-urlencoded"}
STREAM_ROUTES = [
    "/stream",
    "/sync",
    "/sync-args/3?factor=2",
    "/thread",
    "/common/async",
    "/common/sync",
    "/reader/async",
    "/reader/sync",
    "/dependency",
    "/view",
    "/view-sync",
]


class Item(msgspec.Struct):
    name: str


@pytest.fixture(scope="module")
def client():
    with TestClient(api, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize("path", STREAM_ROUTES)
@pytest.mark.parametrize("body", [BODY, b""], ids=["body", "empty"])
def test_each_kind_of_handler_gets_the_body(client, path, body):
    response = client.post(path, content=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert (result["size"], result["sha256"]) == (len(body), hashlib.sha256(body).hexdigest())


@pytest.mark.parametrize("path", ["/echo", "/echo-sync"])
def test_a_streaming_response_reads_the_request(client, path):
    assert client.post(path, content=b"abc").content == b"ABC"


def test_a_django_middleware_that_reads_the_body_leaves_it_for_the_handler(client):
    for path in ("/reader/async", "/reader/sync"):
        assert client.post(path, content=BODY).headers["x-body-size"] == str(len(BODY))
        assert client.post(f"{path}?deny=1", content=BODY).status_code == 403


@pytest.mark.parametrize("path", ["/csrf/async", "/csrf/sync"])
def test_the_csrf_check_reads_the_token_of_a_streamed_form(client, path):
    token = "a" * 32
    body = f"csrfmiddlewaretoken={token}&x=1".encode()
    good = client.post(path, content=body, headers={**FORM, "cookie": f"csrftoken={token}"})
    assert good.status_code == 200, good.text
    assert good.json()["sha256"] == hashlib.sha256(body).hexdigest()
    assert client.post(path, content=b"x=1", headers={**FORM, "cookie": f"csrftoken={token}"}).status_code == 403


def test_a_second_read_gives_no_bytes(client):
    first, second = client.post("/twice", content=b"abc").json()
    assert (first["size"], second["size"]) == (3, 0)


def test_a_sync_loop_on_the_event_loop_is_an_error():
    with TestClient(api) as client, pytest.raises(RuntimeError, match="async for chunk in request.stream"):
        client.post("/for-on-loop", content=b"")


def test_the_body_is_not_available_after_the_stream():
    api = BoltAPI()

    def late_body(request: Request) -> bytes:
        return request.body

    @api.post("/late")
    def late(request: Request):
        for _chunk in request.stream():
            pass
        return len(late_body(request))

    with TestClient(api) as client, pytest.raises(RuntimeError, match="after a read of request.stream"):
        client.post("/late", content=b"abc")


def test_a_helper_can_read_the_body_of_a_streaming_route():
    """Each read of the body gives the same bytes, and the stream then has them too."""
    api = BoltAPI()

    def reads(request: Request) -> list[int]:
        return [len(request.body), len(request["body"]), len(request.get("body"))]

    @api.post("/helper")
    def helper(request: Request):
        return reads(request) + [len(chunk) for chunk in request.stream()]

    with TestClient(api) as client:
        assert client.post("/helper", content=b"abc").json() == [3, 3, 3, 3]


def test_a_route_that_does_not_stream_gives_the_body_as_one_chunk():
    """Bolt cannot see the call in the helper, so it reads the body into memory."""
    api = BoltAPI()

    @api.post("/hidden")
    async def hidden(request: Request):
        return await digest_of(request)

    with TestClient(api) as client:
        assert client.post("/hidden", content=BODY).json()["chunks"] == 1


async def digest_of(request: Request) -> dict:
    return await hash_async(request.stream())


def test_the_logging_middleware_does_not_read_a_streamed_body():
    class LogBody(LoggingMiddleware):
        def __init__(self, get_response):
            super().__init__(get_response, log_body=True)

    api = BoltAPI(middleware=[LogBody])

    @api.post("/logged")
    async def logged(request: Request):
        return await hash_async(request.stream())

    with TestClient(api) as client:
        assert client.post("/logged", content=BODY).json()["size"] == len(BODY)


def typed_body(item: Item) -> str:
    return item.name


async def reads_body(request: Request) -> bytes:
    return request.body


def test_a_route_cannot_stream_and_read_the_whole_body():
    async def body_argument(request: Request, item: Item):
        return [chunk async for chunk in request.stream()]

    async def form_argument(request: Request, name: Annotated[str, Form()]):
        return [chunk async for chunk in request.stream()]

    async def both(request: Request):
        return [request.body, [chunk async for chunk in request.stream()]]

    async def dependency_argument(request: Request, name: Annotated[str, Depends(typed_body)]):
        return [chunk async for chunk in request.stream()]

    async def dependency_body(request: Request, body: Annotated[bytes, Depends(reads_body)]):
        return [chunk async for chunk in request.stream()]

    for handler, name in [
        (body_argument, "the body argument 'item'"),
        (form_argument, "the form argument 'name'"),
        (both, "request.body"),
        (dependency_argument, "the body argument 'item'"),
        (dependency_body, "request.body"),
    ]:
        with pytest.raises(TypeError, match="reads request.stream.*" + name):
            BoltAPI().post("/x")(handler)
