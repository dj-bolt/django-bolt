"""``request.stream()`` in process: each kind of handler, and the refused registrations."""

from __future__ import annotations

import gc
import hashlib
import weakref
from typing import Annotated

import httpx
import msgspec
import pytest
from django.http import HttpRequest

from django_bolt import BoltAPI, Depends, Request, StreamingResponse
from django_bolt.analysis import analyze_handler
from django_bolt.exceptions import RequestBodyTooLarge
from django_bolt.middleware import DjangoMiddleware, LoggingMiddleware
from django_bolt.param_functions import Form, Header
from django_bolt.testing import TestClient
from django_bolt.views import APIView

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
    "/sync-dependency",
    "/sync-dependency-nested",
    "/sync-dependency-mixed",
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


def test_a_generator_method_of_a_view_reads_the_request(client):
    response = client.post("/view-generator", content=BODY)
    assert sum(msgspec.json.decode(line)["size"] for line in response.text.splitlines()) == len(BODY)


@pytest.mark.parametrize("path", ["/helper-dependency", "/helper-dependency-nested"])
def test_a_sync_dependency_can_read_the_stream_in_a_helper(client, path):
    result = client.post(path, content=BODY).json()
    assert result["first"] > 0
    assert result["first"] + result["rest"] == len(BODY)


@pytest.mark.parametrize("raises", [True, False])
def test_the_test_client_reports_an_upload_that_fails_in_a_started_response(raises):
    api = BoltAPI()

    @api.post("/fails")
    async def fails(request: Request):
        async def body():
            async for chunk in request.stream():
                yield chunk
            raise RequestBodyTooLarge()

        return StreamingResponse(body())

    # runbolt cuts the connection, and httpx gives this error for it.
    error = RequestBodyTooLarge if raises else httpx.RemoteProtocolError
    with TestClient(api, raise_server_exceptions=raises) as client, pytest.raises(error):
        client.post("/fails", content=b"abc")


def test_a_django_middleware_that_reads_the_body_leaves_it_for_the_handler(client):
    for path in ("/reader/async", "/reader/sync"):
        assert client.post(path, content=BODY).headers["x-body-size"] == str(len(BODY))
        assert client.post(f"{path}?deny=1", content=BODY).status_code == 403


@pytest.mark.parametrize(
    "path",
    ["/csrf/async", "/csrf/sync", "/csrf-after-hook/async", "/csrf-after-call/async", "/csrf-wrapped/async"],
)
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


def test_a_second_read_of_a_body_in_memory_gives_no_bytes():
    api = BoltAPI(django_middleware=["tests.integration.apps.body_stream.BodyReader"])

    async def helper(request: Request) -> list[int]:
        return [(await hash_async(request.stream()))["size"] for _ in range(2)]

    @api.post("/loaded")
    async def loaded(request: Request):
        return [(await hash_async(request.stream()))["size"] for _ in range(2)]

    @api.post("/hidden")
    async def hidden(request: Request):
        return [*await helper(request), len(request.body)]

    with TestClient(api) as client:
        assert client.post("/loaded", content=b"abc").json() == [3, 0]
        assert client.post("/hidden", content=b"abc").json() == [3, 0, 3]


def test_the_end_of_the_stream_is_an_awaitable():
    """``anext`` can give its default only when ``__anext__`` returns an awaitable."""
    api = BoltAPI()

    @api.post("/end")
    async def end(request: Request):
        stream = request.stream()
        return [(await anext(stream, b"end")).decode() for _ in range(3)]

    with TestClient(api) as client:
        assert client.post("/end", content=b"abc").json() == ["abc", "end", "end"]


def test_a_first_read_during_another_method_of_the_request(monkeypatch):
    """The other method has a borrow of the request. The read must not panic."""
    api = BoltAPI()
    seen = []

    def read(request: Request) -> None:
        seen.append(request.stream())

    @api.post("/borrowed")
    async def borrowed(request: Request):
        original = HttpRequest.build_absolute_uri

        def build(django_request, location=None):
            read(request)
            return original(django_request, location)

        monkeypatch.setattr(HttpRequest, "build_absolute_uri", build)
        request.build_absolute_uri()
        return [(await hash_async(stream))["size"] for stream in seen]

    with TestClient(api) as client:
        assert client.post("/borrowed", content=b"abc").json() == [3]


def test_a_second_await_of_one_read_is_an_error():
    """It must not take the next chunk."""
    api = BoltAPI()

    @api.post("/reused")
    async def reused(request: Request):
        read = anext(request.stream())
        first = await read
        with pytest.raises(RuntimeError, match="cannot reuse"):
            await read
        return len(first)

    with TestClient(api) as client:
        assert client.post("/reused", content=b"abc").json() == 3


class KeepsAMethod:
    """Django middleware that keeps a bound method of the request on the request."""

    seen: list[weakref.ref] = []

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        self.seen.append(weakref.ref(request))
        request.callback = request.get_full_path
        return self.get_response(request)


def test_a_streamed_request_does_not_leak():
    api = BoltAPI(middleware=[DjangoMiddleware(KeepsAMethod)])

    @api.post("/kept")
    async def kept(request: Request):
        return await hash_async(request.stream())

    KeepsAMethod.seen.clear()
    with TestClient(api) as client:
        for _ in range(3):
            assert client.post("/kept", content=b"abc").json()["size"] == 3
    gc.collect()
    assert [ref() for ref in KeepsAMethod.seen] == [None] * 3


def test_a_typed_content_type_header_behind_the_csrf_check():
    api = BoltAPI(django_middleware=["django.middleware.csrf.CsrfViewMiddleware"])

    @api.post("/typed-stream")
    async def typed_stream(request: Request, content_type: Annotated[int, Header(alias="content-type")]):
        return [content_type, (await hash_async(request.stream()))["size"]]

    token = "a" * 32
    headers = {"content-type": "123", "cookie": f"csrftoken={token}", "x-csrftoken": token}
    with TestClient(api) as client:
        assert client.post("/typed-stream", content=b"abc", headers=headers).json() == [123, 3]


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


def test_a_class_based_view_cannot_stream_and_read_the_whole_body():
    class Subscript(APIView):
        async def post(self):
            return [self.request["body"], [chunk async for chunk in self.request.stream()]]

    class Get(APIView):
        async def post(self):
            return [self.request.get("body"), [chunk async for chunk in self.request.stream()]]

    class SetDefault(APIView):
        async def post(self):
            return [self.request.setdefault("body"), [chunk async for chunk in self.request.stream()]]

    for view in (Subscript, Get, SetDefault):
        with pytest.raises(TypeError, match="reads request.stream.*request.body"):
            BoltAPI().view("/x", methods=["POST"])(view)


def test_a_nested_function_can_take_the_request_as_a_default():
    async def positional(request: Request):
        async def chunks(first=1, request=request):
            async for chunk in request.stream():
                yield chunk

        return [chunk async for chunk in chunks()]

    async def keyword(request: Request):
        async def chunks(*, request=request):
            async for chunk in request.stream():
                yield chunk

        return [chunk async for chunk in chunks()]

    async def of_a_view(self):
        async def chunks(req=self.request):
            async for chunk in req.stream():
                yield chunk

        return [chunk async for chunk in chunks()]

    for handler in (positional, keyword, of_a_view):
        assert analyze_handler(handler, request_param_names={"request"}).request_streams_body


def test_a_default_of_a_nested_function_uses_the_names_outside_of_it():
    async def handler(request: Request, client: object):
        def inner(client=request, response=client.stream()):
            return client, response

        return inner

    assert not analyze_handler(handler, request_param_names={"request"}).request_streams_body


def test_an_annotation_of_a_nested_function_can_read_the_request():
    async def handler(request: Request):
        def parse(value: type(request.headers["x-mode"])) -> type(request.query["page"]):
            return value

        return parse

    analysis = analyze_handler(handler, request_param_names={"request"})
    assert analysis.request_needs_headers
    assert analysis.request_needs_query


def test_a_nested_function_with_its_own_self_does_not_read_the_request_of_the_view():
    async def handler(request: Request):
        def factory(self):
            async def chunks(req=self.request):
                async for chunk in req.stream():
                    yield chunk

            return chunks, self.request.stream()

        return factory

    assert not analyze_handler(handler, request_param_names={"request"}).request_streams_body


def test_a_nested_function_with_its_own_request_is_not_a_read_of_the_body():
    api = BoltAPI()

    @api.post("/shadowed")
    async def shadowed(request: Request):
        def send(request):
            return request.stream()

        send_later = lambda request: request.stream()  # noqa: E731
        return [len(request.body), callable(send), callable(send_later)]

    with TestClient(api) as client:
        assert client.post("/shadowed", content=b"abc").json() == [3, True, True]
