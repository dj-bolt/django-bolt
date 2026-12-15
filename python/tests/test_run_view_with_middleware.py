"""``run_view_with_middleware`` runs any request→response view through Django middleware.

Purely middleware execution. No error/status/``api`` coupling. Callable-only core;
templates go through ``render_template_with_middleware``.
"""

from __future__ import annotations

import asyncio
import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import wraps

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.middleware import AuthenticationMiddleware
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse
from django.middleware.csrf import CsrfViewMiddleware, _unmask_cipher_token, get_token, rotate_token
from django.template.response import TemplateResponse
from django.utils.deprecation import MiddlewareMixin
from django.views.decorators.csrf import csrf_exempt

from django_bolt import BoltAPI
from django_bolt._template_response import render_template_response
from django_bolt.middleware import DjangoMiddleware, DjangoMiddlewareStack, django_adapter
from django_bolt.middleware_response import MiddlewareResponse
from django_bolt.responses import HTML, JSON, EventSourceResponse, Response, StreamingResponse
from django_bolt.shortcuts import render_template_with_middleware, run_view_with_middleware
from django_bolt.testing import TestClient


class ProofCallMiddleware:
    """A ``__call__``-only middleware that tags the response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Proof"] = "ran"
        return response


class InnerProofMiddleware:
    """A middleware that only the helper's own stack runs."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response["X-Inner-Proof"] = "ran"
        return response


def test_callable_view_with_kwargs_no_middleware():
    api = BoltAPI()

    async def my_view(django_request, kind="not_found", status_code=404):
        return HttpResponse(f'{{"kind":"{kind}"}}', status=status_code, content_type="application/json")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(
            request,
            view=my_view,
            middleware=False,
            kind="conflict",
            status_code=409,
        )

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 409
    assert response.json() == {"kind": "conflict"}
    assert "x-proof" not in response.headers


def test_sync_callable_view_is_supported():
    api = BoltAPI()

    def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=None)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text == "ok"


@pytest.mark.django_db
@pytest.mark.parametrize("with_middleware", [False, True])
def test_sync_view_reads_the_orm_off_the_event_loop(with_middleware):
    """A sync view runs where Django allows the ORM, also through the stack."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    def my_view(django_request):
        # A synchronous ORM read raises SynchronousOnlyOperation on the loop.
        return HttpResponse(f"users={User.objects.count()}", content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text.startswith("users=")


@pytest.mark.parametrize("body", [b"raw-bytes", bytearray(b"raw-bytes"), memoryview(b"raw-bytes")])
@pytest.mark.parametrize("with_middleware", [False, True])
def test_bytes_view_keeps_the_body(body, with_middleware):
    """bytes, bytearray and memoryview are a raw body, not an empty response."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    def my_view(django_request):
        return body

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.content == b"raw-bytes"


def test_explicit_middleware_stack_runs_around_view():
    api = BoltAPI()
    stack = DjangoMiddlewareStack([ProofCallMiddleware])

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.headers.get("x-proof") == "ran"


def test_middleware_true_reuses_api_stack():
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])])

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        # NOTE: the outer route runs api middleware too; assert inner produced it.
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.headers.get("x-proof") == "ran"


def test_render_template_with_middleware_reuses_shortcuts_render(settings):
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", {"hello.html": "hi {{ name }}"})]},
        }
    ]
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])])

    @api.get("/x")
    async def x(request):
        return await render_template_with_middleware(
            request, "hello.html", context={"name": "world"}, middleware=[InnerProofMiddleware]
        )

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text.strip() == "hi world"
    # The outer route stack also runs, so only the helper's own header proves
    # that the selected stack ran inside the helper.
    assert response.headers.get("x-inner-proof") == "ran"


@pytest.mark.parametrize(
    ("with_helper_middleware", "expected_calls"),
    [(True, ["inner", "outer"]), (False, ["outer"])],
    ids=["helper-stack", "no-helper-middleware"],
)
def test_helper_does_not_run_outer_template_hooks(settings, with_helper_middleware, expected_calls):
    """The helper renders with its own hooks, and the route's hooks come back after."""
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {
                "loaders": [
                    (
                        "django.template.loaders.locmem.Loader",
                        {"inner.html": "inner {{ name }}", "outer.html": "outer {{ name }}"},
                    )
                ]
            },
        }
    ]
    calls = []

    class OuterTemplateHook(MiddlewareMixin):
        def process_template_response(self, request, response):
            calls.append("outer")
            return response

    class InnerTemplateHook(MiddlewareMixin):
        def process_template_response(self, request, response):
            calls.append("inner")
            return response

    api = BoltAPI(middleware=[DjangoMiddlewareStack([OuterTemplateHook])])

    def inner_view(django_request):
        return TemplateResponse(django_request, "inner.html", {"name": "inside"})

    @api.get("/x")
    async def x(request):
        await run_view_with_middleware(
            request,
            view=inner_view,
            middleware=[InnerTemplateHook] if with_helper_middleware else False,
        )
        # The route's own template still sees the outer hook context.
        rendered = render_template_response(TemplateResponse(HttpRequest(), "outer.html", {"name": "outside"}))
        return HttpResponse(rendered.content, content_type="text/html")

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.text == "outer outside"
    assert calls == expected_calls


def test_middleware_true_without_api_stack_runs_no_middleware(settings):
    # A fallback to settings.MIDDLEWARE would add X-Proof.
    settings.MIDDLEWARE = [f"{__name__}.ProofCallMiddleware"]
    api = BoltAPI()  # no Django middleware

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert "x-proof" not in response.headers


def test_middleware_list_builds_stack():
    api = BoltAPI()  # no outer middleware

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=my_view, middleware=[ProofCallMiddleware])

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.headers.get("x-proof") == "ran"


def test_middleware_list_rejects_a_configured_wrapper():
    """A wrapper with constructor options is not silently stripped to its class."""

    class Hook(MiddlewareMixin):
        def __init__(self, get_response, label):
            super().__init__(get_response)
            self.label = label

    api = BoltAPI()

    def view(django_request):
        return HttpResponse("ok", content_type="text/plain")

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="configured DjangoMiddleware"):
            await run_view_with_middleware(request, view=view, middleware=[DjangoMiddleware(Hook, label="helper")])
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/x").status_code == 200


def test_middleware_true_also_runs_inner_around_view():
    calls = []

    class CountingMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            calls.append("run")
            return self.get_response(request)

    api = BoltAPI(middleware=[DjangoMiddlewareStack([CountingMiddleware])])

    async def my_view(django_request):
        return HttpResponse("ok", status=200, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        # Outer route middleware + inner `middleware=True`. `middleware=False` would be one.
        return await run_view_with_middleware(request, view=my_view, middleware=True)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert len(calls) == 2  # inner `middleware=True` reuses the API stack; outer route also runs it


@pytest.mark.parametrize("mixed", [False, True], ids=["hook-only", "compatibility-chain"])
def test_duplicate_hook_entries_keep_distinct_instances(mixed):
    """[Hook, Hook] is two instances, one per configured position."""
    created = []

    class Hook(MiddlewareMixin):
        def __init__(self, get_response):
            super().__init__(get_response)
            self.instance_id = len(created)
            self.calls = []
            created.append(self)

        def process_response(self, request, response):
            self.calls.append(request.path)
            response["X-Hook-Ids"] = response.get("X-Hook-Ids", "") + f",{self.instance_id}"
            return response

    class CallOnly:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            return self.get_response(request)

    stack = DjangoMiddlewareStack([Hook, Hook, CallOnly] if mixed else [Hook, Hook])
    api = BoltAPI()

    def view(django_request):
        return HttpResponse("ok", content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=view, middleware=stack)

    with TestClient(api) as client:
        first = client.get("/x")
        second = client.get("/x")

    assert len(created) == 2
    assert created[0] is not created[1]
    assert created[0].calls is not created[1].calls
    # process_response runs the last middleware first, and each position keeps
    # its own instance across the two helper chains.
    assert first.headers["x-hook-ids"] == ",1,0"
    assert second.headers["x-hook-ids"] == ",1,0"
    assert [len(instance.calls) for instance in created] == [2, 2]


@pytest.mark.parametrize("with_middleware", [False, True], ids=["no-middleware", "middleware"])
def test_a_sync_helper_view_is_rejected_on_a_lane_before_execution(with_middleware):
    """A sync helper view cannot safely run under asyncio.run on a request lane."""
    helper_calls = []

    class HelperLaneHook(MiddlewareMixin):
        def process_request(self, request):
            helper_calls.append("ran")
            return None

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    def view(django_request):
        raise AssertionError("the synchronous helper view must not run")

    stack = DjangoMiddlewareStack([HelperLaneHook])
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    @api.get("/x")
    def x(request):
        with pytest.raises(RuntimeError, match="cannot run a synchronous view on a request lane"):
            asyncio.run(run_view_with_middleware(request, view=view, middleware=stack if with_middleware else False))
        return {"rejected": True}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"rejected": True}
    assert helper_calls == []


@pytest.mark.parametrize("mixed", [False, True], ids=["call-only", "compatibility-chain"])
@pytest.mark.parametrize("async_view", [False, True], ids=["sync-view", "async-view"])
def test_the_helper_view_gets_the_request_that_middleware_passed(mixed, async_view):
    """A call-only middleware can pass a copy of the request to get_response."""

    class CopyingMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            copied = copy.copy(request)
            copied.marker = "copied"
            return self.get_response(copied)

    class Hook(MiddlewareMixin):
        def process_request(self, request):
            return None

    stack = DjangoMiddlewareStack([Hook, CopyingMiddleware] if mixed else [CopyingMiddleware])

    def sync_view(django_request):
        return HttpResponse(getattr(django_request, "marker", "missing"), content_type="text/plain")

    async def async_view_func(django_request):
        return sync_view(django_request)

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        selected_view = async_view_func if async_view else sync_view
        return await run_view_with_middleware(request, view=selected_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.text == "copied"


def test_process_view_template_response_uses_the_request_passed_by_call_middleware(settings):
    """Template hooks of a process_view short-circuit receive the copied request."""
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", {"hello.html": "{{ marker }}"})]},
        }
    ]
    seen = []

    class ShortCircuitTemplateHook(MiddlewareMixin):
        def process_view(self, request, view_func, view_args, view_kwargs):
            return TemplateResponse(request, "hello.html", {"marker": getattr(request, "marker", "original")})

        def process_template_response(self, request, response):
            seen.append(getattr(request, "marker", "original"))
            return response

    class CopyingMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            copied = copy.copy(request)
            copied.marker = "copied"
            return self.get_response(copied)

    stack = DjangoMiddlewareStack([ShortCircuitTemplateHook, CopyingMiddleware])
    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=lambda _request: HttpResponse("view"), middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text.strip() == "copied"
    assert seen == ["copied"]


def test_concurrent_hook_chain_builds_create_one_instance_per_position():
    """The shared registry creates each position's instance once."""
    created = []

    class Hook(MiddlewareMixin):
        def __init__(self, get_response):
            super().__init__(get_response)
            # The lock must cover the constructor, not only the dictionary set.
            time.sleep(0.01)
            created.append(self)

    stack = DjangoMiddlewareStack([Hook])

    with ThreadPoolExecutor(max_workers=8) as pool:
        entries = list(pool.map(lambda _: stack._create_hook_entry(Hook, 0), range(8)))

    assert len(created) == 1
    assert all(entry["instance"] is entries[0]["instance"] for entry in entries)


def test_view_returning_bolt_json_and_html():
    api = BoltAPI()

    def json_view(django_request):
        return JSON({"kind": "not_found"}, status_code=404)

    def html_view(django_request):
        return HTML("<h1>not_found</h1>", status_code=404)

    @api.get("/j")
    async def j(request):
        out = await run_view_with_middleware(request, view=json_view, middleware=False)
        assert type(out) is Response  # plain Bolt Response, not JSON/HTML
        assert not isinstance(out, (JSON, HTML))
        assert out.status_code == 404
        return out

    @api.get("/h")
    async def h(request):
        return await run_view_with_middleware(request, view=html_view, middleware=False)

    with TestClient(api) as client:
        rj = client.get("/j")
        rh = client.get("/h")

    assert rj.status_code == 404 and rj.json() == {"kind": "not_found"}
    assert rh.status_code == 404 and rh.text.strip() == "<h1>not_found</h1>"


def test_view_class_itself_is_not_a_view():
    api = BoltAPI()

    @api.get("/j")
    async def j(request):
        with pytest.raises(TypeError):
            # `view` must be a request→response callable, not the JSON class.
            await run_view_with_middleware(request, view=JSON, middleware=False)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/j").status_code == 200


class CloseableStream:
    def __init__(self):
        self.closed = False
        self.close_count = 0

    def __iter__(self):
        return self

    def __next__(self):
        raise StopIteration

    def close(self):
        self.close_count += 1
        self.closed = True


class AsyncCloseableStream:
    def __init__(self):
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("stream_factory", [CloseableStream, AsyncCloseableStream], ids=["sync", "async"])
def test_a_rejected_bolt_stream_is_closed(stream_factory):
    """The helper closes the preserved Bolt iterator, also when it is async."""
    stream = stream_factory()

    def stream_view(django_request):
        return StreamingResponse(stream)

    api = BoltAPI()

    @api.get("/s")
    async def s(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=stream_view, middleware=False)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/s").status_code == 200

    assert stream.closed is True


def test_rejected_sync_bolt_stream_closes_on_its_creator_thread():
    """A sync view's stream iterator is closed on its thread-sensitive worker."""
    view_threads = []
    close_threads = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def close(self):
            close_threads.append(threading.get_ident())

    stream = Stream()

    def stream_view(django_request):
        view_threads.append(threading.get_ident())
        return StreamingResponse(stream)

    api = BoltAPI()

    @api.get("/s")
    async def s(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=stream_view, middleware=False)
        return {"view": view_threads[0], "close": close_threads[0]}

    with TestClient(api) as client:
        response = client.get("/s")

    payload = response.json()
    assert payload["view"] == payload["close"]


@pytest.mark.parametrize("with_middleware", [False, True])
def test_rejected_sse_closes_the_original_async_iterator(with_middleware):
    closed = []

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            closed.append(True)

    def helper_view(django_request):
        return EventSourceResponse(Stream())

    api = BoltAPI()
    stack = DjangoMiddlewareStack([ProofCallMiddleware]) if with_middleware else False

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=helper_view, middleware=stack)
        return {"closed": closed}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": [True]}


def test_file_or_stream_view_raises():
    api = BoltAPI()

    def stream_view(django_request):
        return StreamingResponse(iter([b"x"]), status_code=200)

    @api.get("/s")
    async def s(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=stream_view, middleware=False)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/s").status_code == 200


class RecordingViewMiddleware:
    """A hook middleware that records the callback and arguments of ``process_view()``."""

    seen: list = []

    def __init__(self, get_response):
        self.get_response = get_response

    def process_view(self, request, view_func, view_args, view_kwargs):
        type(self).seen.append((view_func, view_args, view_kwargs))
        return None


def test_process_view_gets_the_helper_view_and_kwargs():
    """process_view gets the view of the helper and its keyword arguments."""
    RecordingViewMiddleware.seen = []
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RecordingViewMiddleware])])

    def helper_view(django_request, kind="not_found"):
        return HttpResponse(kind, content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=True, kind="not_found")

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    # The outer route runs process_view too; the helper's call is the last one.
    callback, view_args, view_kwargs = RecordingViewMiddleware.seen[-1]
    assert callback is helper_view
    assert view_args == ()
    assert view_kwargs == {"kind": "not_found"}
    assert sum(1 for seen in RecordingViewMiddleware.seen if seen[0] is helper_view) == 1


@pytest.mark.parametrize(
    ("exempt", "expected_status"),
    [(True, 200), (False, 403)],
    ids=["exempt", "not-exempt"],
)
def test_csrf_view_is_respected(exempt, expected_status):
    """CsrfViewMiddleware reads the view's csrf_exempt flag and rejects a tokenless POST."""
    api = BoltAPI()

    def helper_view(django_request):
        return HttpResponse("ok", content_type="text/plain")

    if exempt:
        helper_view = csrf_exempt(helper_view)

    @api.post("/x")
    async def x(request):
        stack = DjangoMiddlewareStack([CsrfViewMiddleware])
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.post("/x")

    assert response.status_code == expected_status


@pytest.mark.parametrize("with_helper_middleware", [False, True])
def test_helper_csrf_rotation_updates_the_outer_cookie(with_helper_middleware):
    """The outer CsrfViewMiddleware must send the secret used by the helper form."""

    class GetTokenMiddleware(MiddlewareMixin):
        def process_view(self, request, view_func, view_args, view_kwargs):
            # Establish the outer secret and require the response to refresh it.
            get_token(request)
            return None

    stack = DjangoMiddlewareStack([CsrfViewMiddleware, GetTokenMiddleware])
    api = BoltAPI(middleware=[stack])

    def helper_view(django_request):
        rotate_token(django_request)
        return HttpResponse(get_token(django_request), content_type="text/plain")

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=with_helper_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    csrf_header = next(header for header in response.headers.get_list("set-cookie") if header.startswith("csrftoken="))
    cookie_secret = csrf_header.split(";", 1)[0].partition("=")[2]
    assert _unmask_cipher_token(response.text) == cookie_secret


def test_a_csrf_rotation_on_a_forwarded_request_copy_reaches_the_outer_request():
    """The refresh comes from the request that rendered the form, not the original."""
    seen = []

    class CopyingMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            copied = copy.copy(request)
            copied.META = dict(request.META)
            return self.get_response(copied)

    stack = DjangoMiddlewareStack([CopyingMiddleware])
    api = BoltAPI()

    def helper_view(django_request):
        rotate_token(django_request)
        seen.append(django_request.META.get("CSRF_COOKIE"))
        return HttpResponse("ok")

    @api.get("/x")
    async def x(request):
        request.META["CSRF_COOKIE"] = "outer-old"
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    csrf_header = next(header for header in response.headers.get_list("set-cookie") if header.startswith("csrftoken="))
    assert csrf_header.split(";", 1)[0].partition("=")[2] == seen[-1]


def test_a_discarded_helper_does_not_replace_the_selected_csrf_cookie():
    """The selected helper's form token matches the delivered CSRF cookie."""
    stack = DjangoMiddlewareStack([CsrfViewMiddleware])
    api = BoltAPI(middleware=[stack])

    def selected_view(django_request):
        return HttpResponse(get_token(django_request), content_type="text/plain")

    def discarded_view(django_request):
        rotate_token(django_request)
        return HttpResponse(get_token(django_request), content_type="text/plain")

    @api.get("/x")
    async def x(request):
        # The outer request has its own refresh pending.
        get_token(request)
        selected = await run_view_with_middleware(request, view=selected_view, middleware=True)
        await run_view_with_middleware(request, view=discarded_view, middleware=True)
        return selected

    with TestClient(api) as client:
        response = client.get("/x")

    csrf_header = next(header for header in response.headers.get_list("set-cookie") if header.startswith("csrftoken="))
    cookie_secret = csrf_header.split(";", 1)[0].partition("=")[2]
    assert _unmask_cipher_token(response.text) == cookie_secret


@pytest.mark.django_db
def test_a_discarded_helper_does_not_replace_the_csrf_secret_with_sessions(settings):
    """With CSRF_USE_SESSIONS the selected helper's secret wins, not the last one."""
    settings.CSRF_USE_SESSIONS = True
    seen_outer = []
    helper_secrets = []

    class Probe(MiddlewareMixin):
        def process_response(self, request, response):
            seen_outer.append(request.META.get("CSRF_COOKIE"))
            return response

    stack = DjangoMiddlewareStack([SessionMiddleware, CsrfViewMiddleware, Probe])
    api = BoltAPI(middleware=[stack])

    def selected_view(django_request):
        rotate_token(django_request)
        helper_secrets.append(("selected", django_request.META["CSRF_COOKIE"]))
        return HttpResponse("selected")

    def discarded_view(django_request):
        rotate_token(django_request)
        helper_secrets.append(("discarded", django_request.META["CSRF_COOKIE"]))
        return HttpResponse("discarded")

    @api.get("/x")
    async def x(request):
        # The outer request has its own secret and a pending refresh.
        get_token(request)
        selected = await run_view_with_middleware(request, view=selected_view, middleware=True)
        await run_view_with_middleware(request, view=discarded_view, middleware=True)
        return selected

    with TestClient(api) as client:
        response = client.get("/x")

    selected = next(secret for kind, secret in helper_secrets if kind == "selected")
    discarded = next(secret for kind, secret in helper_secrets if kind == "discarded")
    assert selected != discarded
    assert seen_outer and seen_outer[-1] == selected
    assert "x-bolt-csrf-refresh" not in response.headers


def test_a_token_rendered_after_the_helper_keeps_the_cookie():
    """A get_token() after the helper is newer than the helper's secret."""
    stack = DjangoMiddlewareStack([CsrfViewMiddleware])
    api = BoltAPI(middleware=[stack])

    def helper_view(django_request):
        return HttpResponse(get_token(django_request), content_type="text/plain")

    @api.get("/x")
    async def x(request):
        helper = await run_view_with_middleware(request, view=helper_view, middleware=True)
        later = get_token(request)
        return HttpResponse(helper.content + b"|" + later.encode(), content_type="text/plain")

    with TestClient(api) as client:
        response = client.get("/x")

    later = response.text.split("|")[1]
    csrf_header = next(header for header in response.headers.get_list("set-cookie") if header.startswith("csrftoken="))
    cookie_secret = csrf_header.split(";", 1)[0].partition("=")[2]
    assert _unmask_cipher_token(later) == cookie_secret


def test_a_lane_bridge_keeps_the_response_csrf_cookie():
    """A sync route's Csrf response hook must not overwrite the response's cookie."""
    api = BoltAPI(middleware=[DjangoMiddleware(CsrfViewMiddleware)])
    delivered = "B" * 32

    @api.get("/x")
    def x(request):
        # The request META holds another secret, with a pending refresh.
        get_token(request)
        response = Response("ok")
        response.set_cookie("csrftoken", delivered)
        return response

    with TestClient(api) as client:
        response = client.get("/x")

    csrf_header = next(header for header in response.headers.get_list("set-cookie") if header.startswith("csrftoken="))
    assert csrf_header.split(";", 1)[0] == f"csrftoken={delivered}"


class AddingViewKwargMiddleware:
    """A hook middleware that adds a keyword argument for the view."""

    def __init__(self, get_response):
        self.get_response = get_response

    def process_view(self, request, view_func, view_args, view_kwargs):
        view_kwargs["added"] = "yes"
        return None


def test_process_view_kwargs_reach_the_view():
    """A keyword that process_view adds reaches the view, also from empty kwargs."""

    def helper_view(django_request, added="no"):
        return HttpResponse(added, content_type="text/plain")

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        stack = DjangoMiddlewareStack([AddingViewKwargMiddleware])
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.content == b"yes"


class DeleteContentTypeMiddleware:
    """A ``__call__``-only middleware that removes the Content-Type."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        del response["Content-Type"]
        return response


def test_a_missing_content_type_stays_missing():
    """A Content-Type that middleware deletes is not replaced with HTML."""
    api = BoltAPI()

    def helper_view(django_request):
        return HttpResponse("ok", content_type="text/plain")

    @api.get("/x")
    async def x(request):
        stack = DjangoMiddlewareStack([DeleteContentTypeMiddleware])
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert "content-type" not in response.headers


@pytest.mark.parametrize("with_middleware", [False, True])
def test_template_response_is_rendered(settings, with_middleware):
    """An unrendered TemplateResponse is rendered, not read as a body."""
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {"loaders": [("django.template.loaders.locmem.Loader", {"hello.html": "hi {{ name }}"})]},
        }
    ]

    class TemplateHookMiddleware(MiddlewareMixin):
        def process_template_response(self, request, response):
            response.context_data["name"] = "hooked"
            return response

    def helper_view(django_request):
        return TemplateResponse(django_request, "hello.html", {"name": "world"})

    api = BoltAPI()
    stack = DjangoMiddlewareStack([TemplateHookMiddleware]) if with_middleware else None

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    # With the stack, process_template_response changes the context first.
    assert response.text.strip() == ("hi hooked" if with_middleware else "hi world")


@pytest.mark.django_db
def test_template_response_without_middleware_renders_on_the_request_lane(settings):
    """A deferred response renders on its lane, including ORM-backed template context."""
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {
                "loaders": [
                    (
                        "django.template.loaders.locmem.Loader",
                        {"users.html": "{% for user in users %}{{ user.username }}{% endfor %}"},
                    )
                ]
            },
        }
    ]
    User.objects.create(username="lane-user")

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    async def helper_view(django_request):
        return TemplateResponse(django_request, "users.html", {"users": User.objects.all()})

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    @api.get("/x")
    def x(request):
        return asyncio.run(run_view_with_middleware(request, view=helper_view, middleware=False))

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text == "lane-user"


@pytest.mark.django_db
@pytest.mark.parametrize("with_middleware", [False, True])
def test_template_response_reads_the_orm(settings, with_middleware):
    """A QuerySet in a TemplateResponse renders within the safe ORM boundary."""
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [],
            "APP_DIRS": False,
            "OPTIONS": {
                "loaders": [
                    (
                        "django.template.loaders.locmem.Loader",
                        {"users.html": "{% for user in users %}{{ user.username }}{% endfor %}"},
                    )
                ]
            },
        }
    ]
    User.objects.create(username="ana")
    stack = DjangoMiddlewareStack([ProofCallMiddleware]) if with_middleware else None

    def helper_view(django_request):
        return TemplateResponse(django_request, "users.html", {"users": User.objects.all()})

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.text == "ana"


@pytest.mark.parametrize("with_middleware", [False, True])
def test_django_streaming_response_is_refused(with_middleware):
    """A Django stream or file response raises, as the docstring says."""
    api = BoltAPI()
    stack = DjangoMiddlewareStack([ProofCallMiddleware]) if with_middleware else None

    def helper_view(django_request):
        return StreamingHttpResponse(iter([b"x"]))

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=helper_view, middleware=stack)
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/x").status_code == 200


def test_the_helper_does_not_change_route_meta():
    """The view and kwargs of the helper live in its context, not in request.state."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])])
    unchanged = []

    @api.get("/x")
    async def x(request):
        meta_before = request.state["_route_meta"]
        view_before = meta_before.get("view_func")
        kwargs_present = "view_kwargs" in meta_before
        kwargs_before = meta_before.get("view_kwargs")
        kwargs_copy = dict(kwargs_before) if isinstance(kwargs_before, dict) else kwargs_before

        def same_meta():
            meta = request.state["_route_meta"]
            return (
                meta is meta_before,
                meta.get("view_func") is view_before,
                ("view_kwargs" in meta) == kwargs_present,
                meta.get("view_kwargs") is kwargs_before,
                meta.get("view_kwargs") == kwargs_copy,
            )

        def helper_view(django_request):
            # The helper must not change these contents while it runs either.
            unchanged.append(same_meta())
            return HttpResponse("ok")

        await run_view_with_middleware(request, view=helper_view, middleware=True)
        return {"unchanged": all(same_meta())}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json()["unchanged"] is True
    assert unchanged == [(True, True, True, True, True)]


def test_process_view_can_short_circuit_the_helper_view():
    """A response from process_view is returned, and the helper view does not run."""
    ran = []

    class ShortCircuitMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def process_view(self, request, view_func, view_args, view_kwargs):
            return HttpResponse("stopped", status=403, content_type="text/plain")

    def helper_view(django_request):
        ran.append(True)
        return HttpResponse("ok")

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        stack = DjangoMiddlewareStack([ShortCircuitMiddleware])
        return await run_view_with_middleware(request, view=helper_view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 403
    assert response.content == b"stopped"
    assert not ran


class AsyncCallableView:
    """A view instance whose ``__call__`` is async."""

    async def __call__(self, django_request):
        return HttpResponse("ok")


@pytest.mark.parametrize("with_middleware", [False, True])
def test_async_callable_instance_is_supported(with_middleware):
    """An instance with an async __call__ is not sent to sync_to_async."""
    api = BoltAPI()
    stack = DjangoMiddlewareStack([ProofCallMiddleware]) if with_middleware else None
    view = AsyncCallableView()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=view, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.content == b"ok"


def test_a_refused_django_stream_is_closed():
    """The TypeError of a stream response closes it first."""
    closed = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            return b"x"

        def close(self):
            closed.append(True)

    def helper_view(django_request):
        return StreamingHttpResponse(Stream())

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=helper_view, middleware=None)
        return {"closed": closed}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": [True]}


def test_a_django_stream_replaced_by_middleware_is_closed():
    """A buffered replacement must not orphan a Django StreamingHttpResponse."""
    stream = CloseableStream()

    class ReplaceStreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            self.get_response(request)
            return HttpResponse("replacement")

    def helper_view(django_request):
        return StreamingHttpResponse(stream)

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=[ReplaceStreamMiddleware])

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.content == b"replacement"
    assert stream.closed is True


@pytest.mark.parametrize("middleware_layout", ["call-only", "response-hook"])
def test_a_middleware_stream_replaced_by_an_outer_middleware_is_closed(middleware_layout):
    """Streams returned by inner middleware layers are closed when outer layers replace them."""
    stream = CloseableStream()

    class InnerCallStreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            return StreamingHttpResponse(stream)

    class OuterCallReplaceMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            self.get_response(request)
            return HttpResponse("replacement")

    class InnerResponseStreamMiddleware(MiddlewareMixin):
        def process_response(self, request, response):
            return StreamingHttpResponse(stream)

    class OuterResponseReplaceMiddleware(MiddlewareMixin):
        def process_response(self, request, response):
            return HttpResponse("replacement")

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        if middleware_layout == "call-only":
            stack = DjangoMiddlewareStack([OuterCallReplaceMiddleware, InnerCallStreamMiddleware])
        else:
            stack = DjangoMiddlewareStack([OuterResponseReplaceMiddleware, InnerResponseStreamMiddleware])
        return await run_view_with_middleware(request, view=lambda _request: HttpResponse("view"), middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.content == b"replacement"
    assert stream.closed is True


@pytest.mark.parametrize("with_middleware", [False, True])
def test_an_explicitly_empty_cookie_path_is_kept(with_middleware):
    """An empty cookie path scopes to the request directory; it is not "/"."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    def helper_view(django_request):
        # A Bolt response: its raw cookie list survives, and Django's
        # SimpleCookie (which cannot tell "" from an unset Path) is bypassed.
        response = Response("ok")
        response.set_cookie("x", "v", path="")
        return response

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert "Path=/" not in response.headers["set-cookie"]


@pytest.mark.parametrize("with_middleware", [False, True])
def test_an_explicitly_empty_cookie_path_of_a_django_response_is_kept(with_middleware):
    """A Django response morsel with an empty Path is not turned into "/"."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    def helper_view(django_request):
        # A plain Django response has no preserved raw cookie list, so its
        # morsel goes through django_cookie_tuples.
        response = HttpResponse("ok")
        response.set_cookie("x", "v", path="")
        return response

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert "Path=/" not in response.headers["set-cookie"]


def test_a_refused_middleware_stream_is_closed():
    """A Django stream returned by middleware is closed before the TypeError."""
    closed = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            return b"x"

        def close(self):
            closed.append(True)

    class StreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            return StreamingHttpResponse(Stream())

    def helper_view(django_request):
        return HttpResponse("ok")

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        stack = DjangoMiddlewareStack([StreamMiddleware])
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=helper_view, middleware=stack)
        return {"closed": closed}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": [True]}


def test_a_bolt_stream_replaced_by_middleware_is_closed():
    """A buffered replacement must not orphan the view's discarded stream."""
    stream = CloseableStream()

    class ReplaceStreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            self.get_response(request)
            return HttpResponse("replacement")

    def helper_view(django_request):
        return StreamingResponse(stream)

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=helper_view, middleware=[ReplaceStreamMiddleware])

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert response.content == b"replacement"
    assert stream.closed is True
    assert stream.close_count == 1


def test_a_stream_body_of_a_middleware_response_is_closed():
    """A MiddlewareResponse with a stream in body stays a stream, and it is closed."""
    stream = CloseableStream()

    def helper_view(_django_request):
        # The constructor keeps _body_kind at bytes, but to_tuple() reads the
        # stream body as a stream. The Django conversion must agree.
        return MiddlewareResponse(200, {}, StreamingResponse(stream))

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=helper_view, middleware=False)
        return {"closed": stream.closed, "count": stream.close_count}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": True, "count": 1}


@pytest.mark.parametrize("mixed", [False, True], ids=["hook-only", "mixed-chain"])
def test_a_stream_from_process_request_is_closed_when_replaced(mixed):
    """A process_request stream is owned before its own process_response runs."""
    stream = CloseableStream()

    class RequestThenReplace(MiddlewareMixin):
        def process_request(self, request):
            return StreamingHttpResponse(stream)

        def process_response(self, request, response):
            return HttpResponse("replacement")

    class ForwardingCallMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            return self.get_response(request)

    classes = [RequestThenReplace, ForwardingCallMiddleware] if mixed else [RequestThenReplace]
    stack = DjangoMiddlewareStack(classes)
    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        response = await run_view_with_middleware(request, view=lambda _r: HttpResponse("ok"), middleware=stack)
        return {"closed": stream.closed, "count": stream.close_count, "body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": True, "count": 1, "body": "replacement"}


def test_a_failing_final_stream_closer_is_a_type_error():
    """A closer failure keeps the documented TypeError, with the cause chained."""

    class BrokenStream:
        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def close(self):
            raise OSError("close failed")

    class LaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([LaneHook])])

    def helper_view(_django_request):
        return StreamingResponse(BrokenStream())

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body") as caught:
            await run_view_with_middleware(request, view=helper_view, middleware=True)
        return {"cause": type(caught.value.__cause__).__name__}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"cause": "OSError"}


class ErrorStream:
    """A stream whose close() records the call and then raises."""

    def __init__(self, error=None):
        self.error = error
        self.close_count = 0

    def __iter__(self):
        return self

    def __next__(self):
        raise StopIteration

    def close(self):
        self.close_count += 1
        if self.error is not None:
            raise self.error


def test_cancellation_wins_over_a_final_cleanup_failure():
    """A cancellation saved from a discarded stream is not replaced by an OSError."""
    discarded = ErrorStream(asyncio.CancelledError())
    aclose_calls = []

    class FailingAsyncIterator:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            aclose_calls.append(True)
            raise OSError("final close failed")

    class ReplaceStreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            self.get_response(request)
            return StreamingHttpResponse(FailingAsyncIterator())

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        try:
            await run_view_with_middleware(
                request, view=lambda _r: StreamingResponse(discarded), middleware=[ReplaceStreamMiddleware]
            )
        except asyncio.CancelledError:
            return {"cancelled": True, "discarded": discarded.close_count, "aclose": len(aclose_calls)}
        return {"cancelled": False, "discarded": discarded.close_count, "aclose": len(aclose_calls)}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"cancelled": True, "discarded": 1, "aclose": 1}


def test_cancellation_of_exception_cleanup_wins_over_the_original_error():
    """A CancelledError from cleanup is not hidden by the exception that caused it."""
    discarded = ErrorStream(asyncio.CancelledError())

    class RaiseAfterStream:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            self.get_response(request)
            raise ValueError("after stream")

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        try:
            await run_view_with_middleware(
                request, view=lambda _r: StreamingResponse(discarded), middleware=[RaiseAfterStream]
            )
        except asyncio.CancelledError:
            return {"cancelled": True, "discarded": discarded.close_count}
        except ValueError:
            return {"cancelled": False, "discarded": discarded.close_count}
        return {"cancelled": None, "discarded": discarded.close_count}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"cancelled": True, "discarded": 1}


@pytest.mark.parametrize("with_middleware", [False, True], ids=["shortcut", "stack"])
def test_the_source_of_a_buffered_stream_response_is_closed(with_middleware):
    """A MiddlewareResponse wrapping a Django stream keeps its source owned."""
    closers = []
    django_response = StreamingHttpResponse(CloseableStream())
    django_response._resource_closers.append(lambda: closers.append(True))
    wrapped = django_adapter._to_bolt_response(django_response)
    assert wrapped._stream_source is django_response

    api = BoltAPI()
    helper_stack = DjangoMiddlewareStack([ProofCallMiddleware]) if with_middleware else False

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=lambda _r: wrapped, middleware=helper_stack)
        return {"closers": closers}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closers": [True]}


def test_a_hidden_source_of_a_buffered_final_response_is_closed():
    """A final buffered response still closes the stream hidden behind it."""
    closers = []
    source = StreamingHttpResponse(CloseableStream())
    source._resource_closers.append(lambda: closers.append(True))
    buffered = MiddlewareResponse(200, {}, b"buffered")
    buffered._stream_source = source

    # Loop-safe middleware only: the stack does not need a lane.
    api = BoltAPI(middleware=[DjangoMiddlewareStack([CsrfViewMiddleware])])

    @api.get("/x")
    async def x(request):
        await run_view_with_middleware(request, view=lambda _r: buffered, middleware=True)
        return {"closers": closers}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closers": [True]}


def test_a_stream_from_process_exception_is_closed_when_replaced():
    """A process_exception stream is owned until the final response is chosen."""
    stream = CloseableStream()

    class Replace(MiddlewareMixin):
        def process_response(self, request, response):
            return HttpResponse("replacement")

    class ExceptionStream(MiddlewareMixin):
        def process_request(self, request):
            return None

        def process_exception(self, request, exc):
            return StreamingHttpResponse(stream)

    stack = DjangoMiddlewareStack([Replace, ExceptionStream])
    api = BoltAPI()

    def helper_view(_django_request):
        raise ValueError("boom")

    @api.get("/x")
    async def x(request):
        response = await run_view_with_middleware(request, view=helper_view, middleware=stack)
        return {"closed": stream.closed, "count": stream.close_count, "body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": True, "count": 1, "body": "replacement"}


def test_a_304_of_the_helper_has_no_body():
    """A 304 has no body: Actix writes the bytes that it gets."""

    class NotModified:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            return HttpResponse("leaked-body", status=304)

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=lambda _r: HttpResponse("ok"), middleware=[NotModified])

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 304
    assert response.content == b""


def test_a_205_of_the_helper_has_no_body():
    """A 205 has no body (RFC 9110 §15.3.6)."""

    class ResetContent:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            return HttpResponse("reset", status=205)

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=lambda _r: HttpResponse("ok"), middleware=[ResetContent])

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 205
    assert response.content == b""


@pytest.mark.parametrize("status", [205, 304], ids=["reset-content", "not-modified"])
def test_a_bodyless_status_of_a_route_has_no_body(status):
    """The final response builder keeps the body empty for 205 and 304."""
    api = BoltAPI()

    @api.get("/x")
    async def x():
        return Response(b"leaked-body", status_code=status)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == status
    assert response.content == b""


@pytest.mark.django_db
def test_a_blocking_session_save_under_a_lane_loop_stays_on_the_lane(settings, monkeypatch):
    """A database-backed session save runs on the lane, not on another thread."""
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.db"

    save_threads = []
    original_save = SessionStore.save

    def save(self, *args, **kwargs):
        save_threads.append(threading.get_ident())
        return original_save(self, *args, **kwargs)

    monkeypatch.setattr(SessionStore, "save", save)
    api = BoltAPI(middleware=[DjangoMiddlewareStack([SessionMiddleware])])
    lane_threads = []

    async def helper_view(django_request):
        django_request.session["k"] = "v"
        return HttpResponse("ok")

    @api.get("/x")
    def x(request):
        lane_threads.append(threading.get_ident())
        response = asyncio.run(run_view_with_middleware(request, view=helper_view, middleware=True))
        return {"status": response.status_code, "body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"status": 200, "body": "ok"}
    assert save_threads
    assert set(save_threads) == {lane_threads[0]}


@pytest.mark.django_db
def test_a_helper_session_write_is_not_lost():
    """The helper shares the request's session store, so both writes remain."""
    api = BoltAPI(middleware=[DjangoMiddlewareStack([SessionMiddleware])])

    def helper_view(django_request):
        django_request.session["inner"] = "I"
        return HttpResponse("ok")

    @api.get("/x")
    async def x(request):
        request.session["outer"] = "O"
        await run_view_with_middleware(request, view=helper_view, middleware=True)
        return {"session": dict(request.session)}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json()["session"] == {"outer": "O", "inner": "I"}


@pytest.mark.parametrize(
    "bolt_user, expected",
    [(True, "jwt-user"), (False, "AnonymousUser")],
    ids=["bolt-authenticated", "no-bolt-user"],
)
def test_a_helper_view_sees_the_effective_user(bolt_user, expected):
    """A kept Bolt identity is visible on the helper's Django request."""

    class FakeUser:
        is_authenticated = True

        def __str__(self):
            return "jwt-user"

    api = BoltAPI(middleware=[DjangoMiddlewareStack([SessionMiddleware, AuthenticationMiddleware])])

    async def helper_view(django_request):
        return HttpResponse(f"user={django_request.user}|auser={await django_request.auser()}")

    @api.get("/x")
    async def x(request):
        if bolt_user:
            request.user = FakeUser()
        response = await run_view_with_middleware(request, view=helper_view, middleware=True)
        return {"body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json()["body"] == f"user={expected}|auser={expected}"


@pytest.mark.parametrize(
    "case",
    ["bolt-no-middleware", "django-no-middleware", "bolt-hook-stack", "django-hook-stack"],
)
def test_suspending_async_stream_cleanup_is_bridged_from_a_request_lane(case):
    """Async iterator finalizers may suspend while the helper itself runs inline on a lane."""
    closed = []

    class AsyncStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            await asyncio.sleep(0)
            closed.append(threading.get_ident())

    async def helper_view(django_request):
        stream = AsyncStream()
        if case.startswith("django-"):
            return StreamingHttpResponse(stream)
        return StreamingResponse(stream)

    class HelperLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])
    helper_stack = DjangoMiddlewareStack([HelperLaneHook]) if case.endswith("hook-stack") else False

    @api.get("/x")
    def x(request):
        assert django_adapter.in_lane_mode()
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            django_adapter.drive_on_lane(run_view_with_middleware(request, view=helper_view, middleware=helper_stack))
        return {"closed": bool(closed)}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": True}


def test_sync_bolt_stream_closes_on_a_request_lane_without_a_loop():
    """A sync iterator closer runs on the lane, with no invalid sync_to_async hop."""
    lane_threads = []
    close_threads = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def close(self):
            close_threads.append(threading.get_ident())

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    async def helper_view(django_request):
        return StreamingResponse(Stream())

    @api.get("/x")
    def x(request):
        lane_threads.append(threading.get_ident())
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            django_adapter.drive_on_lane(run_view_with_middleware(request, view=helper_view, middleware=False))
        return {"lane": lane_threads[0], "closers": close_threads}

    with TestClient(api) as client:
        response = client.get("/x")

    payload = response.json()
    assert payload["closers"] == [payload["lane"]]


def test_sync_stream_closes_on_a_request_lane_with_an_active_loop():
    """A sync closer stays on the lane while asyncio.run() holds a loop there."""
    lane_threads = []
    close_threads = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            raise StopIteration

        def close(self):
            close_threads.append(threading.get_ident())

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    async def helper_view(django_request):
        return StreamingResponse(Stream())

    @api.get("/x")
    def x(request):
        lane_threads.append(threading.get_ident())
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            asyncio.run(run_view_with_middleware(request, view=helper_view, middleware=False))
        return {"lane": lane_threads[0], "closers": close_threads}

    with TestClient(api) as client:
        response = client.get("/x")

    payload = response.json()
    assert payload["closers"] == [payload["lane"]]


@pytest.mark.parametrize("with_middleware", [False, True], ids=["shortcut", "stack"])
def test_django_stream_resource_closers_run_on_a_loopless_request_lane(with_middleware):
    """Django response resources close on the lane, without an event-loop hop."""
    lane_threads = []
    closer_threads = []

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    class HelperLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])
    helper_stack = DjangoMiddlewareStack([HelperLaneHook]) if with_middleware else False

    async def helper_view(django_request):
        response = StreamingHttpResponse(iter([b"x"]))
        response._resource_closers.append(lambda: closer_threads.append(threading.get_ident()))
        return response

    @api.get("/x")
    def x(request):
        lane_threads.append(threading.get_ident())
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            django_adapter.drive_on_lane(run_view_with_middleware(request, view=helper_view, middleware=helper_stack))
        return {"lane": lane_threads[0], "closers": closer_threads}

    with TestClient(api) as client:
        response = client.get("/x")

    payload = response.json()
    assert payload["closers"] == [payload["lane"]]


def test_async_django_stream_is_closed_before_releasing_the_request_lane():
    """The final Django async iterator and its resources are closed on the lane."""
    events = []
    owner_threads = []

    class AsyncStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            # Exercise a genuinely suspending finalizer: lane dispatch cannot
            # await this coroutine inline and must bridge it to the worker loop.
            await asyncio.sleep(0)
            events.append(("aclose", threading.get_ident()))

    class LaneStreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            owner_threads.append(threading.get_ident())
            response = StreamingHttpResponse(AsyncStream())
            response._resource_closers.append(lambda: events.append(("resource", threading.get_ident())))
            return response

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])
    stack = DjangoMiddlewareStack([LaneStreamMiddleware])

    async def helper_view(django_request):
        return HttpResponse("ok")

    @api.get("/x")
    def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=stack)
        return {
            "events": [(name, thread) for name, thread in events],
            "owner": owner_threads[0],
        }

    with TestClient(api) as client:
        response = client.get("/x")

    payload = response.json()
    assert [name for name, _thread in payload["events"]] == ["aclose", "resource"]
    assert payload["events"][1][1] == payload["owner"]


def test_sync_middleware_stream_closers_run_before_releasing_the_request_lane():
    """Synchronous response closers run on the lane that created their resources."""
    owner_threads = []
    closer_threads = []

    class Stream:
        def __iter__(self):
            return self

        def __next__(self):
            return b"x"

        def close(self):
            closer_threads.append(threading.get_ident())

    class LaneStreamMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            owner_threads.append(threading.get_ident())
            return StreamingHttpResponse(Stream())

    api = BoltAPI()
    stack = DjangoMiddlewareStack([LaneStreamMiddleware])

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=lambda _request: HttpResponse("ok"), middleware=stack)
        return {"owner": owner_threads[0], "closers": closer_threads}

    with TestClient(api) as client:
        response = client.get("/x")

    payload = response.json()
    assert payload["closers"] == [payload["owner"]]


@pytest.mark.parametrize("with_middleware", [False, True])
@pytest.mark.parametrize("async_view", [False, True])
def test_same_name_cookies_with_different_paths_survive(with_middleware, async_view):
    """Two cookies with one name and different paths are two Set-Cookie headers."""

    def set_cookies(django_request):
        response = Response("ok")
        response.set_cookie("sid", "one", path="/one")
        response.set_cookie("sid", "two", path="/two")
        return response

    async def set_cookies_async(django_request):
        return set_cookies(django_request)

    view = set_cookies_async if async_view else set_cookies
    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=view, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    cookies = response.headers.get_list("set-cookie")
    assert any("sid=one" in cookie and "Path=/one" in cookie for cookie in cookies)
    assert any("sid=two" in cookie and "Path=/two" in cookie for cookie in cookies)


@pytest.mark.parametrize("with_middleware", [False, True])
def test_same_name_cookies_with_different_domains_survive(with_middleware):
    """Two cookies with one name and different domains are two Set-Cookie headers."""

    def set_cookies(django_request):
        response = Response("ok")
        response.set_cookie("sid", "one", domain="a.example")
        response.set_cookie("sid", "two", domain="b.example")
        return response

    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=set_cookies, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    cookies = response.headers.get_list("set-cookie")
    assert any("sid=one" in cookie and "Domain=a.example" in cookie for cookie in cookies)
    assert any("sid=two" in cookie and "Domain=b.example" in cookie for cookie in cookies)


@pytest.mark.parametrize("with_middleware", [False, True])
def test_cookie_attributes_survive_the_round_trip(with_middleware):
    """Path (also empty), Domain, Secure, HttpOnly, SameSite, Max-Age=0 and Expires."""

    def set_cookie(django_request):
        response = Response("ok")
        response.set_cookie(
            "attrs",
            "v",
            max_age=0,
            expires="Wed, 21 Oct 2015 07:28:00 GMT",
            path="",
            domain="example.com",
            secure=True,
            httponly=True,
            samesite="Strict",
        )
        return response

    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=set_cookie, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    cookie = response.headers["set-cookie"]
    assert cookie.startswith("attrs=v")
    assert "Max-Age=0" in cookie
    assert "Expires=Wed, 21 Oct 2015 07:28:00 GMT" in cookie
    assert "Domain=example.com" in cookie
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    # An explicitly empty path is not "/".
    assert "Path=/" not in cookie


@pytest.mark.parametrize("with_middleware", [False, True])
def test_a_single_cookie_still_works(with_middleware):
    """The ordinary one-cookie response is unchanged."""

    def set_cookie(django_request):
        response = Response("ok")
        response.set_cookie("session", "abc", httponly=True)
        return response

    api = BoltAPI(middleware=[DjangoMiddlewareStack([ProofCallMiddleware])] if with_middleware else [])

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=set_cookie, middleware=with_middleware)

    with TestClient(api) as client:
        response = client.get("/x")

    cookie = response.headers["set-cookie"]
    assert cookie.startswith("session=abc")
    assert "HttpOnly" in cookie


# --- Cookie reconciliation: identity is (name, path, domain) ---------------


def _hook_cookie_middleware(action):
    class Hook(MiddlewareMixin):
        def process_response(self, request, response):
            action(response)
            return response

    return Hook


def _call_cookie_middleware(action):
    class Call:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            response = self.get_response(request)
            action(response)
            return response

    return Call


def _run_cookie_case(action, view, layout):
    api = BoltAPI()
    if layout == "none":
        middleware = False
    else:
        factory = _call_cookie_middleware if layout == "call" else _hook_cookie_middleware
        middleware = DjangoMiddlewareStack([factory(action)])

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=view, middleware=middleware)

    with TestClient(api) as client:
        return client.get("/x")


def _two_paths(django_request):
    response = Response("ok")
    response.set_cookie("sid", "one", path="/one")
    response.set_cookie("sid", "two", path="/two")
    return response


async def _two_paths_async(django_request):
    return _two_paths(django_request)


def _set_cookies_by_scope(response) -> dict[tuple[str, str], str]:
    """Map (Path, Domain) to the Set-Cookie header of the client response."""
    cookies = {}
    for header in response.headers.get_list("set-cookie"):
        parts = header.split("; ")
        path = next((part for part in parts if part.startswith("Path=")), "Path=/")
        domain = next((part for part in parts if part.startswith("Domain=")), "Domain=")
        cookies[(path, domain)] = header
    return cookies


def _update_value(response):
    response.cookies["sid"].set("sid", "changed", "changed")


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_value_change_at_one_scope_keeps_the_other(layout):
    """The /two morsel changes; the raw /one cookie survives."""
    response = _run_cookie_case(_update_value, _two_paths, layout)

    cookies = _set_cookies_by_scope(response)
    assert cookies[("Path=/one", "Domain=")].startswith("sid=one")
    assert cookies[("Path=/two", "Domain=")].startswith("sid=changed")
    assert len(response.headers.get_list("set-cookie")) == 2


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_an_httponly_change_at_one_scope_keeps_the_other(layout):
    def action(response):
        response.cookies["sid"]["httponly"] = True

    response = _run_cookie_case(action, _two_paths, layout)

    assert len(response.headers.get_list("set-cookie")) == 2
    cookies = _set_cookies_by_scope(response)
    assert "HttpOnly" not in cookies[("Path=/one", "Domain=")]
    assert "HttpOnly" in cookies[("Path=/two", "Domain=")]


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_flag_of_a_later_scope_is_not_inherited_from_an_earlier_one(layout):
    """The baseline is the final raw cookie, so an explicit flag is a change."""

    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "one", path="/one", secure=True, httponly=True)
        response.set_cookie("sid", "two", path="/two")
        return response

    def action(response):
        response.set_cookie("sid", "updated", path="/two", secure=True, httponly=True)

    response = _run_cookie_case(action, view, layout)

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == 2
    cookies = _set_cookies_by_scope(response)
    assert "Secure" in cookies[("Path=/one", "Domain=")]
    assert "HttpOnly" in cookies[("Path=/one", "Domain=")]
    updated = cookies[("Path=/two", "Domain=")]
    assert updated.startswith("sid=updated")
    assert "Secure" in updated
    assert "HttpOnly" in updated


@pytest.mark.parametrize("attribute", ["secure", "httponly"])
@pytest.mark.parametrize("layout", ["call", "hook"])
def test_an_unset_flag_is_empty_and_can_be_enabled(attribute, layout):
    """Django's unset default is "", and a hook can add the flag from there."""
    seen = []

    def action(response):
        morsel = response.cookies["sid"]
        seen.append(morsel[attribute])
        morsel[attribute] = True

    response = _run_cookie_case(action, lambda _django_request: Response("ok").set_cookie("sid", "v"), layout)

    assert seen == [""]
    expected = "Secure" if attribute == "secure" else "HttpOnly"
    assert expected in response.headers["set-cookie"].split("; ")


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_the_exposed_morsel_of_a_host_only_cookie_has_no_inherited_domain(layout):
    """A morsel that comes from a final raw cookie has a host-only Domain."""

    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "public", path="/one", domain="example.com")
        response.set_cookie("sid", "private", path="/two")
        return response

    seen = []

    def action(response):
        seen.append(response.cookies["sid"]["domain"])
        response.cookies["sid"]["httponly"] = True

    response = _run_cookie_case(action, view, layout)

    assert seen == [""]
    headers = response.headers.get_list("set-cookie")
    assert any(
        header.startswith("sid=private") and "HttpOnly" in header and "Domain=" not in header for header in headers
    )


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_absent_morsel_attributes_stay_readable(layout):
    """A reserved Morsel key is cleared to its empty default, not removed."""

    def view(django_request):
        return Response("ok").set_cookie("sid", "v", samesite=False)

    seen = []

    def action(response):
        morsel = response.cookies["sid"]
        seen.append((morsel["max-age"], morsel["expires"], morsel["samesite"]))

    response = _run_cookie_case(action, view, layout)

    assert seen == [("", "", "")]
    assert response.headers["set-cookie"].startswith("sid=v")


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_secure_and_samesite_change_at_one_scope_keeps_the_other(layout):
    def action(response):
        morsel = response.cookies["sid"]
        morsel["secure"] = True
        morsel["samesite"] = "Strict"

    response = _run_cookie_case(action, _two_paths, layout)

    cookies = _set_cookies_by_scope(response)
    assert "Secure" not in cookies[("Path=/one", "Domain=")]
    assert "Secure" in cookies[("Path=/two", "Domain=")]
    assert "SameSite=Strict" in cookies[("Path=/two", "Domain=")]


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_path_change_keeps_the_old_scope(layout):
    """The new path is another cookie; the old scope is not deleted."""

    def action(response):
        response.cookies["sid"]["path"] = "/new"

    response = _run_cookie_case(action, _two_paths, layout)

    cookies = _set_cookies_by_scope(response)
    assert ("Path=/one", "Domain=") in cookies
    assert ("Path=/two", "Domain=") in cookies
    assert ("Path=/new", "Domain=") in cookies
    assert len(response.headers.get_list("set-cookie")) == 3


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_changed_cookie_scope_updates_an_existing_destination(layout):
    def action(response):
        response.set_cookie("sid", "updated", path="/one")

    response = _run_cookie_case(action, _two_paths, layout)

    cookies = _set_cookies_by_scope(response)
    assert len(cookies) == 2
    assert cookies[("Path=/one", "Domain=")].startswith("sid=updated")
    assert cookies[("Path=/two", "Domain=")].startswith("sid=two")


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_domain_change_keeps_the_old_scope(layout):
    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "one", domain="a.example")
        response.set_cookie("sid", "two", domain="b.example")
        return response

    def action(response):
        response.cookies["sid"]["domain"] = "c.example"

    response = _run_cookie_case(action, view, layout)

    cookies = _set_cookies_by_scope(response)
    assert ("Path=/", "Domain=a.example") in cookies
    assert ("Path=/", "Domain=b.example") in cookies
    assert ("Path=/", "Domain=c.example") in cookies


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_delete_cookie_header_keeps_the_other_scope(layout):
    def action(response):
        response.delete_cookie("sid", path="/two")

    response = _run_cookie_case(action, _two_paths, layout)

    cookies = _set_cookies_by_scope(response)
    assert cookies[("Path=/one", "Domain=")].startswith("sid=one")
    deleted = cookies[("Path=/two", "Domain=")]
    assert deleted.startswith('sid=""')
    assert "Max-Age=0" in deleted


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_new_scope_of_a_kept_name_adds_a_cookie(layout):
    def action(response):
        response.set_cookie("sid", "three", path="/three")

    response = _run_cookie_case(action, _two_paths, layout)

    cookies = _set_cookies_by_scope(response)
    assert ("Path=/one", "Domain=") in cookies
    assert ("Path=/two", "Domain=") in cookies
    assert ("Path=/three", "Domain=") in cookies


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_cleared_cookie_collection_stays_cleared(layout):
    def action(response):
        response.cookies.clear()

    response = _run_cookie_case(action, _two_paths, layout)

    assert response.headers.get_list("set-cookie") == []


@pytest.mark.parametrize(
    "remove",
    [
        pytest.param(lambda response: response.cookies.clear(), id="clear"),
        pytest.param(lambda response: response.cookies.__delitem__("sid"), id="del"),
        pytest.param(lambda response: response.cookies.pop("sid"), id="pop"),
    ],
)
@pytest.mark.parametrize("path", ["/two", "/three"])
@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_removed_and_reset_name_does_not_restore_old_scopes(remove, path, layout):
    """A name that middleware removed and set again is a new cookie."""

    def action(response):
        remove(response)
        response.set_cookie("sid", "new", path=path)

    response = _run_cookie_case(action, _two_paths, layout)

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == 1
    assert headers[0].startswith("sid=new")
    assert f"Path={path}" in headers[0].split("; ")


@pytest.mark.parametrize("extra", [False, True], ids=["two-cookies", "three-cookies"])
@pytest.mark.parametrize("layout", ["call", "hook"])
def test_removing_one_cookie_does_not_shift_an_edit_of_another(extra, layout):
    def view(django_request):
        response = Response("ok")
        response.set_cookie("a", "1", path="/a")
        response.set_cookie("b", "2", path="/b")
        if extra:
            response.set_cookie("c", "3", path="/c")
        return response

    def action(response):
        response.cookies.pop("a")
        response.cookies["b"]["httponly"] = True

    response = _run_cookie_case(action, view, layout)

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == (2 if extra else 1)
    cookies = _set_cookies_by_scope(response)
    assert ("Path=/a", "Domain=") not in cookies
    assert "HttpOnly" in cookies[("Path=/b", "Domain=")]
    if extra:
        assert cookies[("Path=/c", "Domain=")].startswith("c=3")


def test_helper_csp_nonce_does_not_replace_the_enclosing_request_nonce():
    class OuterNonceMiddleware(MiddlewareMixin):
        def process_request(self, request):
            request._csp_nonce = "outer"
            return None

        def process_response(self, request, response):
            response["Content-Security-Policy"] = f"script-src 'nonce-{request._csp_nonce}'"
            return response

    class InnerNonceMiddleware(MiddlewareMixin):
        def process_request(self, request):
            request._csp_nonce = "inner"
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([OuterNonceMiddleware])])

    @api.get("/x")
    async def x(request):
        async def helper_view(django_request):
            assert django_request._csp_nonce == "inner"
            return HttpResponse("helper")

        await run_view_with_middleware(request, view=helper_view, middleware=[InnerNonceMiddleware])
        return HTML(f'<script nonce="{request.state["_csp_nonce"]}">run()</script>')

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.status_code == 200
    assert 'nonce="outer"' in response.text
    assert response.headers["content-security-policy"] == "script-src 'nonce-outer'"


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_a_leading_dot_domain_replaces_the_equivalent_existing_scope(layout):
    """Domain=.example.com and Domain=example.com identify the same cookie scope."""

    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "root", domain="example.com")
        response.set_cookie("sid", "subdomain", domain="sub.example.com")
        return response

    def action(response):
        response.cookies["sid"]["domain"] = ".example.com"
        response.cookies["sid"].set("sid", "updated", "updated")

    response = _run_cookie_case(action, view, layout)
    headers = response.headers.get_list("set-cookie")

    assert len(headers) == 2
    assert any(header.startswith("sid=updated") and "Domain=example.com" in header for header in headers)
    assert any(header.startswith("sid=subdomain") and "Domain=sub.example.com" in header for header in headers)


def test_two_hooks_keep_a_clear_from_an_earlier_one():
    """The removal record is shared by the hooks of one response."""

    class Clearer(MiddlewareMixin):
        def process_response(self, request, response):
            response.cookies.clear()
            return response

    class Setter(MiddlewareMixin):
        def process_response(self, request, response):
            response.set_cookie("sid", "new", path="/two")
            return response

    # Response hooks run the last middleware first: Clearer, then Setter.
    stack = DjangoMiddlewareStack([Setter, Clearer])
    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(request, view=_two_paths, middleware=stack)

    with TestClient(api) as client:
        response = client.get("/x")

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == 1
    assert headers[0].startswith("sid=new")
    assert "Path=/two" in headers[0]


def _empty_path_view(django_request):
    response = Response("ok")
    response.set_cookie("sid", "v", path="", domain="example.com", samesite="Strict")
    return response


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_an_httponly_change_keeps_an_empty_path(layout):
    def action(response):
        response.cookies["sid"]["httponly"] = True

    response = _run_cookie_case(action, _empty_path_view, layout)

    parts = response.headers["set-cookie"].split("; ")
    assert "Path=" in parts  # the empty path, not "/"
    assert "HttpOnly" in parts
    assert "Domain=example.com" in parts
    assert "Secure" not in parts
    assert "SameSite=Strict" in parts


@pytest.mark.parametrize(
    ("action", "wire_attribute"),
    [
        pytest.param(lambda response: response.cookies["sid"].__setitem__("secure", True), "Secure", id="secure"),
        pytest.param(
            lambda response: response.cookies["sid"].__setitem__("samesite", "Lax"), "SameSite=Lax", id="samesite"
        ),
        pytest.param(lambda response: response.cookies["sid"].__setitem__("max-age", 60), "Max-Age=60", id="max-age"),
        pytest.param(
            lambda response: response.cookies["sid"].__setitem__("expires", "Wed, 21 Oct 2015 07:28:00 GMT"),
            "Expires=Wed, 21 Oct 2015 07:28:00 GMT",
            id="expires",
        ),
    ],
)
@pytest.mark.parametrize("layout", ["call", "hook"])
def test_an_attribute_change_keeps_an_empty_path(action, wire_attribute, layout):
    response = _run_cookie_case(action, _empty_path_view, layout)

    assert len(response.headers.get_list("set-cookie")) == 1
    parts = response.headers["set-cookie"].split("; ")
    assert "Path=" in parts
    assert wire_attribute in parts


@pytest.mark.parametrize("layout", ["none", "call", "hook"])
def test_cookies_with_different_names_still_work(layout):
    def view(django_request):
        response = Response("ok")
        response.set_cookie("a", "1")
        response.set_cookie("b", "2")
        return response

    response = _run_cookie_case(lambda _response: None, view, layout)

    values = response.headers.get_list("set-cookie")
    assert any(header.startswith("a=1") for header in values)
    assert any(header.startswith("b=2") for header in values)


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_duplicates_at_one_scope_are_not_collapsed(layout):
    """Two raw entries with one name and scope stay two entries."""

    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "a", path="/same")
        response.set_cookie("sid", "b", path="/same")
        return response

    unchanged = _run_cookie_case(lambda _response: None, view, layout)
    assert len(unchanged.headers.get_list("set-cookie")) == 2

    changed = _run_cookie_case(_update_value, view, layout)
    headers = changed.headers.get_list("set-cookie")
    # Only the last entry of the scope is reconciled; the other one stays.
    assert len(headers) == 2
    assert any(header.startswith("sid=a") for header in headers)
    assert any(header.startswith("sid=changed") for header in headers)


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_middleware_can_add_a_cookie_with_a_new_name(layout):
    def action(response):
        response.set_cookie("other", "1")

    response = _run_cookie_case(action, _two_paths, layout)

    headers = response.headers.get_list("set-cookie")
    assert any(header.startswith("other=1") for header in headers)
    assert any(header.startswith("sid=one") for header in headers)
    assert any(header.startswith("sid=two") for header in headers)


@pytest.mark.parametrize("layout", ["none", "call", "hook"])
def test_inherited_morsel_attributes_are_not_new_scopes(layout):
    """SimpleCookie reuses a morsel, so an omitted Domain is inherited, not changed."""

    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "public", path="/one", domain="example.com")
        response.set_cookie("sid", "private", path="/two")  # no Domain
        return response

    response = _run_cookie_case(lambda _response: None, view, layout)

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == 2
    assert any(header.startswith("sid=public") and "Domain=example.com" in header for header in headers)
    # The retained morsel inherited example.com; the raw cookie has no domain.
    assert any(header.startswith("sid=private") and "Domain=" not in header for header in headers)


@pytest.mark.parametrize("layout", ["call", "hook"])
def test_an_attribute_change_does_not_inherit_a_domain(layout):
    def view(django_request):
        response = Response("ok")
        response.set_cookie("sid", "public", path="/one", domain="example.com")
        response.set_cookie("sid", "private", path="/two")
        return response

    def action(response):
        response.cookies["sid"]["httponly"] = True

    response = _run_cookie_case(action, view, layout)

    headers = response.headers.get_list("set-cookie")
    assert len(headers) == 2
    assert any(header.startswith("sid=public") and "Domain=example.com" in header for header in headers)
    assert any(
        header.startswith("sid=private") and "HttpOnly" in header and "Domain=" not in header for header in headers
    )


@pytest.mark.parametrize("fail", [False, True], ids=["success", "failure"])
def test_helper_middleware_state_is_isolated_from_outer_request(fail):
    """Nested helper attributes stay local to the helper invocation."""

    class OuterStateMiddleware(MiddlewareMixin):
        def process_request(self, request):
            request.marker = "outer"

    class InnerStateMiddleware(MiddlewareMixin):
        def process_request(self, request):
            request.marker = "inner"

    api = BoltAPI(middleware=[DjangoMiddlewareStack([OuterStateMiddleware])])

    @api.get("/x")
    async def x(request):
        async def helper_view(django_request):
            assert django_request.marker == "inner"
            if fail:
                raise ValueError("helper failed")
            return HttpResponse("ok")

        if fail:
            with pytest.raises(ValueError, match="helper failed"):
                await run_view_with_middleware(request, view=helper_view, middleware=[InnerStateMiddleware])
        else:
            await run_view_with_middleware(request, view=helper_view, middleware=[InnerStateMiddleware])
        return {"marker": request.state.get("marker")}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"marker": "outer"}


def test_rejected_django_async_stream_closes_original_iterator():
    """Django's response.close() does not close an async streaming iterator."""
    closed = []

    class AsyncStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def aclose(self):
            closed.append(True)

    def helper_view(django_request):
        return StreamingHttpResponse(AsyncStream())

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body"):
            await run_view_with_middleware(request, view=helper_view, middleware=False)
        return {"closed": closed}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"closed": [True]}


def test_connection_header_removes_named_response_headers():
    class ConnectionHeaderMiddleware(MiddlewareMixin):
        def process_response(self, request, response):
            response["Connection"] = "keep-alive, X-Transport, Content-Type"
            response["X-Transport"] = "private"
            response["X-Public"] = "visible"
            response["Content-Type"] = "application/private"
            return response

    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        return await run_view_with_middleware(
            request,
            view=lambda _django_request: Response("ok"),
            middleware=[ConnectionHeaderMiddleware],
        )

    with TestClient(api) as client:
        response = client.get("/x")

    assert "connection" not in response.headers
    assert "x-transport" not in response.headers
    assert "content-type" not in response.headers
    assert response.headers["x-public"] == "visible"


def test_rejected_bolt_stream_cleanup_error_is_chained_to_type_error():
    class BrokenStream(CloseableStream):
        def close(self):
            raise OSError("close failed")

    stream = BrokenStream()
    api = BoltAPI()

    @api.get("/x")
    async def x(request):
        with pytest.raises(TypeError, match="cannot return a file or a stream body") as exc_info:
            await run_view_with_middleware(
                request, view=lambda _django_request: StreamingResponse(stream), middleware=False
            )
        assert isinstance(exc_info.value.__cause__, OSError)
        assert str(exc_info.value.__cause__) == "close failed"
        return {"ok": True}

    with TestClient(api) as client:
        assert client.get("/x").json() == {"ok": True}


def test_django_resource_closer_failure_is_logged_and_does_not_stop_cleanup(caplog):
    response = HttpResponse("ok")
    calls = []

    def broken():
        calls.append("broken")
        raise OSError("closer failed")

    def healthy():
        calls.append("healthy")

    response._resource_closers = [broken, healthy]
    django_adapter._close_response_resources(response)

    assert calls == ["broken", "healthy"]
    assert "Django response resource closer failed" in caplog.text
    assert "closer failed" in caplog.text


def test_async_view_with_hook_only_middleware_runs_from_an_active_request_lane():
    middleware_calls = []
    view_calls = []

    class SyncLaneHook(MiddlewareMixin):
        def process_request(self, request):
            middleware_calls.append("ran")
            return None

    stack = DjangoMiddlewareStack([SyncLaneHook])

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    # The outer stack makes this route eligible for request-lane dispatch;
    # the recording hook remains only in the helper stack.
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    async def helper_view(django_request):
        await asyncio.sleep(0)
        view_calls.append("ran")
        return HttpResponse("ok")

    @api.get("/x")
    def x(request):
        response = async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=stack)
        return {"status": response.status_code, "body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"status": 200, "body": "ok"}
    assert middleware_calls == ["ran"]
    assert view_calls == ["ran"]


def test_async_view_without_middleware_runs_on_an_active_request_lane_loop():
    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    # The outer middleware puts this synchronous route on a request lane.
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    async def helper_view(django_request):
        await asyncio.sleep(0)
        return HttpResponse("ok")

    @api.get("/x")
    def x(request):
        response = asyncio.run(run_view_with_middleware(request, view=helper_view, middleware=False))
        return {"status": response.status_code, "body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"status": 200, "body": "ok"}


def test_sync_lane_middleware_rejects_an_async_only_inner_stack_before_execution():
    calls = []

    class SyncCallMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            calls.append("sync")
            return self.get_response(request)

    class AsyncOnlyMiddleware:
        sync_capable = False
        async_capable = True

        def __init__(self, get_response):
            self.get_response = get_response

        async def __call__(self, request):
            calls.append("async")
            return await self.get_response(request)

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    stack = DjangoMiddlewareStack([SyncCallMiddleware, AsyncOnlyMiddleware])
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    async def helper_view(django_request):
        return HttpResponse("ok")

    @api.get("/x")
    def x(request):
        with pytest.raises(RuntimeError, match="middleware stack that requires an event loop"):
            async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=stack)
        return {"rejected": True}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"rejected": True}
    assert calls == []


def test_mixed_lane_stack_rejects_a_suspending_async_view_before_middleware():
    calls = []

    class SyncCallMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            calls.append("call")
            return self.get_response(request)

    class HookMiddleware(MiddlewareMixin):
        def process_request(self, request):
            calls.append("hook")
            return None

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    stack = DjangoMiddlewareStack([HookMiddleware, SyncCallMiddleware])
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    async def helper_view(django_request):
        await asyncio.sleep(0)
        return HttpResponse("ok")

    @api.get("/x")
    def x(request):
        with pytest.raises(RuntimeError, match="async view through synchronous Django middleware"):
            async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=stack)
        return {"rejected": True}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"rejected": True}
    assert calls == []


@pytest.mark.django_db
@pytest.mark.parametrize("with_helper_middleware", [False, True])
def test_a_sync_decorator_of_an_async_helper_view_can_read_the_orm_on_a_lane(with_helper_middleware):
    """The sync decorator reads the ORM on the lane before returning its coroutine."""
    User.objects.create(username="lane-user")

    async def async_view(django_request, count):
        await asyncio.sleep(0)
        return HttpResponse(str(count))

    def sync_decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            count = User.objects.count()
            return view(*args, count=count, **kwargs)

        return wrapper

    helper_view = sync_decorator(async_view)
    helper_middleware = DjangoMiddlewareStack([CsrfViewMiddleware]) if with_helper_middleware else False

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    @api.get("/x")
    def x(request):
        response = async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=helper_middleware)
        return {"status": response.status_code, "body": response.content.decode()}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"status": 200, "body": "1"}


@pytest.mark.parametrize("view_kind", ["function", "instance", "decorated"])
def test_a_suspending_async_helper_view_is_rejected_before_lane_middleware(view_kind):
    """A lane-bound sync chain cannot drive an async terminal inline if it suspends."""
    calls = []

    class SyncCallMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            calls.append("sync")
            return self.get_response(request)

    class AsyncCallableView:
        async def __call__(self, django_request):
            await asyncio.sleep(0)
            return HttpResponse("ok")

    def sync_decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            return view(*args, **kwargs)

        return wrapper

    async def suspending_view(django_request):
        await asyncio.sleep(0)
        return HttpResponse("ok")

    helper_views = {
        "function": suspending_view,
        "instance": AsyncCallableView(),
        "decorated": sync_decorator(suspending_view),
    }
    helper_view = helper_views[view_kind]

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    stack = DjangoMiddlewareStack([SyncCallMiddleware])
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    @api.get("/x")
    def x(request):
        with pytest.raises(RuntimeError, match="cannot run an async view through synchronous Django middleware"):
            async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=stack)
        return {"rejected": True}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"rejected": True}
    assert calls == []


@pytest.mark.parametrize("view_kind", ["function", "instance", "decorated"])
def test_a_non_suspending_async_helper_view_runs_through_lane_middleware(view_kind):
    """Only async terminals that can suspend are rejected by the lane preflight."""
    calls = []

    class SyncCallMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            calls.append("sync")
            return self.get_response(request)

    class AsyncCallableView:
        async def __call__(self, django_request):
            return HttpResponse("ok")

    def sync_decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            return view(*args, **kwargs)

        return wrapper

    async def non_suspending_view(django_request):
        return HttpResponse("ok")

    helper_views = {
        "function": non_suspending_view,
        "instance": AsyncCallableView(),
        "decorated": sync_decorator(non_suspending_view),
    }
    helper_view = helper_views[view_kind]

    class RouteLaneHook(MiddlewareMixin):
        def process_request(self, request):
            return None

    stack = DjangoMiddlewareStack([SyncCallMiddleware])
    api = BoltAPI(middleware=[DjangoMiddlewareStack([RouteLaneHook])])

    @api.get("/x")
    def x(request):
        response = async_to_sync(run_view_with_middleware)(request, view=helper_view, middleware=stack)
        return {"status": response.status_code, "body": response.content.decode(), "calls": calls}

    with TestClient(api) as client:
        response = client.get("/x")

    assert response.json() == {"status": 200, "body": "ok", "calls": ["sync"]}
