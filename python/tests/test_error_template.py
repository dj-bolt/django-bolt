"""``render_error_template`` runs the Django middleware of the originating API.

The helper must reuse the API stack for ``middleware=True`` (no
``settings.MIDDLEWARE`` fallback, no ``get_django_middleware_stack(api)`` call),
treat ``False`` and ``None`` the same, and accept an explicit stack or a list.
"""

from __future__ import annotations

import asyncio

import pytest
from django.utils.deprecation import MiddlewareMixin

from django_bolt import BoltAPI
from django_bolt._view_context import _current_api
from django_bolt.auth import APIKeyAuthentication, IsAuthenticated
from django_bolt.error_handlers import BoltError
from django_bolt.middleware import DjangoMiddlewareStack
from django_bolt.responses import JSON, Response
from django_bolt.shortcuts import render_error_template
from django_bolt.testing import AsyncTestClient, TestClient


class ProofCallMiddleware:
    """A ``__call__``-only middleware that tags the response."""

    calls = 0

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        type(self).calls += 1
        response = self.get_response(request)
        response["X-Proof"] = "call"
        return response


class ProofHookMiddleware(MiddlewareMixin):
    """A hook middleware that tags the response and counts its instances."""

    instances = 0
    requests = 0

    def __init__(self, get_response):
        type(self).instances += 1
        super().__init__(get_response)

    def process_request(self, request):
        type(self).requests += 1
        request.proof = "hook"

    def process_response(self, request, response):
        response["X-Proof"] = getattr(request, "proof", "hook")
        return response


def _formatter(middleware):
    """Make an async formatter that renders an error template."""

    async def formatter(error: BoltError, request) -> Response:
        return await render_error_template(
            request,
            "test_dashboard.html",
            {"title": "error"},
            error=error,
            middleware=middleware,
        )

    return formatter


def _api_with_stack(stack: DjangoMiddlewareStack) -> BoltAPI:
    """An API whose Django middleware stack is the one that the test gives."""
    return BoltAPI(middleware=[stack], error_formatter=_formatter(True))


@pytest.mark.parametrize("how", [True, "stack", "list"])
def test_middleware_runs_for_the_originating_api(how):
    """``True`` reuses the API stack; an explicit stack and a list also run it."""
    ProofCallMiddleware.calls = 0
    stack = DjangoMiddlewareStack([ProofCallMiddleware])
    if how is True:
        api = _api_with_stack(stack)
    elif how == "stack":
        api = BoltAPI(error_formatter=_formatter(stack))
    else:
        api = BoltAPI(error_formatter=_formatter([ProofCallMiddleware]))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert response.headers.get("x-proof") == "call"
    # With True, the API stack runs around the formatter and the helper runs it again.
    assert ProofCallMiddleware.calls == (2 if how is True else 1)


@pytest.mark.parametrize("middleware", [False, None])
def test_false_and_none_run_no_middleware(middleware):
    """``False`` and ``None`` are identical: the helper adds no middleware.

    The Django middleware of the API still wraps the error formatter, as it
    does for every 404 of an API that has it, so one call is expected.
    """
    ProofCallMiddleware.calls = 0
    api = BoltAPI(
        middleware=[DjangoMiddlewareStack([ProofCallMiddleware])],
        error_formatter=_formatter(middleware),
    )

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert ProofCallMiddleware.calls == 1


def test_true_without_an_api_stack_runs_no_middleware():
    """``True`` with no Django middleware of the API runs no middleware."""
    api = BoltAPI(error_formatter=_formatter(True))

    with TestClient(api) as client:
        response = client.get("/nowhere")

    assert response.status_code == 404
    assert "x-proof" not in response.headers


def test_true_reuses_the_instances_and_does_not_mutate_the_stack():
    """The stack is reused, not re-spawned, and the helper does not bind it."""
    ProofHookMiddleware.requests = 0
    stack = DjangoMiddlewareStack([ProofHookMiddleware])
    stack_instance = stack
    api = _api_with_stack(stack)

    @api.get("/boom")
    async def boom():
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        first = client.get("/boom")
        instances_after_first = ProofHookMiddleware.instances
        bound_after_first = stack_instance.get_response
        second = client.get("/boom")

    assert first.status_code == 500
    assert second.status_code == 500
    assert first.headers.get("x-proof") == "hook"
    assert second.headers.get("x-proof") == "hook"
    # The API stack and the helper chain each entered the hook, for each request.
    assert ProofHookMiddleware.requests == 4
    # The helper chain reuses the hook instance of the stack; it spawns none.
    assert ProofHookMiddleware.instances == instances_after_first
    # The helper ran its own chain and left the stack of the API untouched.
    assert stack_instance.get_response is bound_after_first


def test_true_uses_the_stack_of_a_python_exception_route():
    """A handler error reaches the formatter with the same API context."""
    stack = DjangoMiddlewareStack([ProofCallMiddleware])
    api = _api_with_stack(stack)

    @api.get("/boom")
    async def boom():
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    assert response.headers.get("x-proof") == "call"


class RecordingViewMiddleware:
    """A hook middleware that records the callback of ``process_view()``."""

    seen: list = []

    def __init__(self, get_response):
        self.get_response = get_response

    def process_view(self, request, view_func, view_args, view_kwargs):
        type(self).seen.append(view_func)
        return None


def test_render_error_template_process_view_gets_its_view():
    """The template view is the callback, not the route handler that failed."""
    RecordingViewMiddleware.seen = []
    stack = DjangoMiddlewareStack([RecordingViewMiddleware])
    api = BoltAPI(error_formatter=_formatter(stack))

    @api.get("/boom")
    async def boom():
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert response.status_code == 500
    assert RecordingViewMiddleware.seen
    # The outer route runs process_view with its handler; the helper's call
    # runs last, with the view that renders the template.
    assert RecordingViewMiddleware.seen[-1] is not boom


def test_a_failing_error_template_does_not_call_the_formatter_again():
    """A missing template fails the formatter once; the default response follows."""
    calls = []

    async def formatter(error, request):
        calls.append(error)
        return await render_error_template(request, "missing_template.html", {"title": "error"}, error=error)

    # A mixed stack uses the compatibility chain, which answers the exception.
    stack = DjangoMiddlewareStack([ProofHookMiddleware, ProofCallMiddleware])
    api = BoltAPI(middleware=[stack], error_formatter=formatter)

    @api.get("/boom")
    async def boom():
        raise ValueError("boom")

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/boom")

    assert len(calls) == 1
    # The default response of the original error, not a second format of it.
    assert response.status_code == 500


def test_a_failing_middleware_of_the_error_page_does_not_call_the_formatter_again():
    """An exception of the middleware around the template escapes once too."""
    calls = []

    class RaisingMiddleware:
        def __init__(self, get_response):
            self.get_response = get_response

        def __call__(self, request):
            self.get_response(request)
            raise RuntimeError("middleware failed")

    async def formatter(error, request):
        calls.append(error)
        stack = DjangoMiddlewareStack([RaisingMiddleware])
        return await render_error_template(
            request, "test_dashboard.html", {"title": "error"}, error=error, middleware=stack
        )

    api = BoltAPI(error_formatter=formatter)

    with TestClient(api, raise_server_exceptions=False) as client:
        response = client.get("/nowhere")

    assert len(calls) == 1
    # The default response of the original error, not a second format of it.
    assert response.status_code == 404


class ChildStackMiddleware:
    """A middleware of the mounted API that counts its calls."""

    calls = 0

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        type(self).calls += 1
        response = self.get_response(request)
        response["X-Stack"] = "child"
        return response


class ParentStackMiddleware:
    """A middleware of the parent API that counts its calls."""

    calls = 0

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        type(self).calls += 1
        response = self.get_response(request)
        response["X-Stack"] = "parent"
        return response


def test_a_mounted_child_error_template_uses_the_child_stack():
    """The error page of a mounted route reuses the middleware of its own API."""
    ChildStackMiddleware.calls = 0
    ParentStackMiddleware.calls = 0
    auth = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]
    child = BoltAPI(error_formatter=_formatter(True), middleware=[DjangoMiddlewareStack([ChildStackMiddleware])])
    parent = BoltAPI(middleware=[DjangoMiddlewareStack([ParentStackMiddleware])])

    @child.get("/private", auth=auth, guards=[IsAuthenticated()])
    def private(request):
        return {}

    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/v2/private")

    assert response.status_code == 401
    assert response.headers.get("x-stack") == "child"
    # The route chain and the helper chain both use the child stack.
    assert ChildStackMiddleware.calls == 2
    assert ParentStackMiddleware.calls == 0


class OtherStackMiddleware:
    """A middleware of the second mounted API that counts its calls."""

    calls = 0

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        type(self).calls += 1
        response = self.get_response(request)
        response["X-Stack"] = "other"
        return response


@pytest.mark.asyncio
async def test_concurrent_mounted_apis_keep_their_stacks():
    """Concurrent error templates of two mounted APIs each use their own stack."""
    ChildStackMiddleware.calls = 0
    OtherStackMiddleware.calls = 0
    auth = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]
    child_a = BoltAPI(error_formatter=_formatter(True), middleware=[DjangoMiddlewareStack([ChildStackMiddleware])])
    child_b = BoltAPI(middleware=[DjangoMiddlewareStack([OtherStackMiddleware])])
    parent = BoltAPI()

    @child_a.get("/private", auth=auth, guards=[IsAuthenticated()])
    def private_a(request):
        return {}

    @child_b.get("/private", auth=auth, guards=[IsAuthenticated()])
    def private_b(request):
        return {}

    parent.mount("/a", child_a)
    parent.mount("/b", child_b)

    async with AsyncTestClient(parent) as client:
        response_a, response_b = await asyncio.gather(client.get("/a/private"), client.get("/b/private"))

    assert response_a.status_code == 401
    assert response_b.status_code == 401
    assert response_a.headers["x-stack"] == "child"
    assert response_b.headers["x-stack"] == "other"
    # Each route chain and each helper chain used its own stack.
    assert ChildStackMiddleware.calls == 2
    assert OtherStackMiddleware.calls == 2


def test_a_mounted_child_validation_error_uses_the_child_stack():
    """A Rust error before dispatch still selects the API that owns the route."""
    ChildStackMiddleware.calls = 0
    ParentStackMiddleware.calls = 0
    child = BoltAPI(error_formatter=_formatter(True), middleware=[DjangoMiddlewareStack([ChildStackMiddleware])])
    parent = BoltAPI(middleware=[DjangoMiddlewareStack([ParentStackMiddleware])])

    @child.get("/items/{item_id}")
    def item(item_id: int):
        return {"item_id": item_id}

    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/v2/items/not-an-int")

    assert response.status_code == 422
    assert response.headers.get("x-stack") == "child"
    # No route chain ran: the helper chain is the only one.
    assert ChildStackMiddleware.calls == 1
    assert ParentStackMiddleware.calls == 0


def test_a_mounted_child_guard_error_uses_the_child_api_for_a_sync_formatter():
    """RustAnswer::read() formats a 401 with the API that owns the matched route."""
    seen = []
    handler_ids = []

    def formatter(error, request):
        seen.append(_current_api.get())
        handler_ids.append(request.state.get("_handler_id"))
        return JSON({"detail": error.detail}, status_code=error.status)

    child = BoltAPI(error_formatter=formatter, middleware=[DjangoMiddlewareStack([ChildStackMiddleware])])
    parent = BoltAPI(middleware=[DjangoMiddlewareStack([ParentStackMiddleware])])
    auth = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]

    @child.get("/private", auth=auth, guards=[IsAuthenticated()])
    def private(request):
        return {}

    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/v2/private")

    assert response.status_code == 401
    # read() carried the matched handler id into the formatter request.
    assert handler_ids and handler_ids[0] is not None
    assert seen == [child]


def test_a_mounted_child_guard_error_uses_the_child_stack_for_an_async_formatter():
    """The deferred formatting of the same 401 uses the child middleware stack."""
    ChildStackMiddleware.calls = 0
    ParentStackMiddleware.calls = 0
    handler_ids = []

    async def formatter(error, request):
        handler_ids.append(request.state.get("_handler_id"))
        return await render_error_template(request, "test_dashboard.html", {"title": "error"}, error=error)

    child = BoltAPI(error_formatter=formatter, middleware=[DjangoMiddlewareStack([ChildStackMiddleware])])
    parent = BoltAPI(middleware=[DjangoMiddlewareStack([ParentStackMiddleware])])
    auth = [APIKeyAuthentication(api_keys={"secret"}, header="x-api-key")]

    @child.get("/private", auth=auth, guards=[IsAuthenticated()])
    def private(request):
        return {}

    parent.mount("/v2", child)

    with TestClient(parent) as client:
        response = client.get("/v2/private")

    assert response.status_code == 401
    assert response.headers.get("x-stack") == "child"
    assert ParentStackMiddleware.calls == 0
    # The arguments of the deferred formatter carried the matched handler id.
    assert handler_ids and handler_ids[0] is not None
