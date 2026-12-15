from __future__ import annotations

import inspect
from asyncio.events import _get_running_loop
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django.http import HttpResponse
from django.template import loader
from django.template.response import SimpleTemplateResponse
from django.utils.module_loading import import_string

from ._template_response import DJANGO_HOOKS, render_template_response
from ._view_context import _current_api
from .concurrency import in_lane_mode, in_lane_request_context, run_orm_blocking
from .enums import MediaType
from .middleware import django_adapter
from .middleware.django_adapter import (
    DjangoMiddleware,
    DjangoMiddlewareStack,
    _to_bolt_response,
    _to_django_response,
)
from .middleware.django_loader import get_django_middleware_stack
from .middleware_response import _BODY_BYTES
from .responses import Response

if TYPE_CHECKING:
    from .error_handlers import BoltError


# The content type of HTML(), and of render() in Django.
_HTML_CONTENT_TYPE = "text/html; charset=utf-8"

# Headers that describe one connection or the framing of a body. Rust or Actix
# sets the final values, so a header from a Django response must not override
# them after middleware changes the body.
_HOP_BY_HOP_HEADERS = frozenset(
    (
        "connection",
        "content-length",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    )
)


def render(
    request,
    template_name: str,
    context=None,
    content_type: str | MediaType = _HTML_CONTENT_TYPE,
    status=200,
    using=None,
):
    """
    Render a Django template to a Response.

    The arguments have the meaning that they have in django.shortcuts.render().
    The default content type is "text/html; charset=utf-8", as for HTML().
    Bolt sends a content_type that you pass with no change.
    """
    content = loader.render_to_string(template_name, context, request, using=using)
    return Response(content=content, media_type=content_type, status_code=status)


def _resolve_middleware(middleware: Any):
    """
    Return a ``DjangoMiddlewareStack`` or None.

    - ``middleware=False`` / ``middleware=None`` -> no middleware.
    - ``middleware=True`` -> reuse the originating ``BoltAPI``'s
      ``DjangoMiddlewareStack`` (read lazily via the ``_current_api`` ContextVar).
      If the API has no Django middleware -> no middleware. NO ``settings.MIDDLEWARE``
      fallback. ``settings.MIDDLEWARE`` still arrives when
      ``BoltAPI(django_middleware=True)`` loads it into ``api._middleware``.
    - ``middleware=<DjangoMiddlewareStack>`` -> custom stack.
    - ``middleware=[...]`` -> explicit classes/dotted paths.

    Hook middleware instances are shared with the stack, not re-spawned.
    ``__call__``-only middleware gets an instance for the helper's chain, because
    it wraps that chain's terminal. Nothing stores anything across calls, and
    the API's stack is not rebound.
    """
    if middleware is False or middleware is None:
        return None

    if middleware is True:
        return get_django_middleware_stack(_current_api.get())

    if isinstance(middleware, DjangoMiddlewareStack):
        return middleware

    if isinstance(middleware, (list, tuple)):
        classes = []
        for entry in middleware:
            if isinstance(entry, DjangoMiddleware):
                if entry.init_kwargs:
                    # A class has no place for constructor options here, and
                    # dropping them would change the middleware silently.
                    raise TypeError(
                        "middleware list entries cannot be configured DjangoMiddleware instances; "
                        "pass the middleware class or a DjangoMiddlewareStack instead"
                    )
                entry = entry.middleware_class
            elif isinstance(entry, str):
                entry = import_string(entry)
            classes.append(entry)
        return DjangoMiddlewareStack(classes)

    raise TypeError(
        "middleware must be True, False, None, a DjangoMiddlewareStack, "
        "or a list of middleware classes or dotted paths, "
        f"not {type(middleware).__name__}"
    )


async def _call_view(view: Callable[..., Any], django_request, kwargs: dict[str, Any]):
    """Call a view and await its result. A sync view runs on a thread."""
    if django_adapter._is_async_callable(view):
        result = view(django_request, **kwargs)
    elif in_lane_mode():
        # A synchronous decorator around an async view can do sync ORM work
        # before it returns its coroutine. Keep the wrapper on the request
        # lane, but temporarily clear the active loop for that synchronous call.
        if (
            _get_running_loop() is not None
            and django_adapter._is_async_callable_for_lane(view)
            and not django_adapter._is_async_callable(view)
        ):
            result = run_orm_blocking(lambda: view(django_request, **kwargs))
        else:
            # The lane owns this thread and its thread-local state. A thread hop
            # would leave that state behind.
            result = view(django_request, **kwargs)
    else:
        # A sync view can block or read the ORM. Run it where Django allows
        # that, as the __call__ of a middleware runs.
        result = await sync_to_async(view, thread_sensitive=True)(django_request, **kwargs)
    if inspect.isawaitable(result):
        result = (
            django_adapter._await_helper_result_on_bridge(result)
            if in_lane_mode() and _get_running_loop() is None
            else await result
        )
    return result


def _make_template_view(template_name: str, context: dict[str, Any], status: int, using: str | None):
    """Return the view that middleware runs for the error page."""

    def view(django_request):
        content = loader.render_to_string(template_name, context, django_request, using=using)
        return HttpResponse(content, status=status, content_type="text/html; charset=utf-8")

    return view


async def _close_stream_body(body, original=None) -> None:
    """Close the source iterator of a rejected stream body, without iterating it."""
    original = original if original is not None else getattr(body, "_bolt_original_content", None)
    content = original if original is not None else getattr(body, "content", body)
    aclose = getattr(content, "aclose", None)
    if aclose is not None:
        result = aclose()
        if inspect.isawaitable(result):
            if in_lane_mode() and _get_running_loop() is None:
                django_adapter._await_helper_result_on_bridge(result)
            else:
                await result
        return
    close = getattr(content, "close", None)
    if callable(close):
        # A request lane owns the thread that created the iterator. With no
        # loop, run the closer in this context. Under an active loop, run it
        # here too, with the loop hidden from Django's ORM guard. An off-lane
        # call hops.
        if in_lane_mode():
            if _get_running_loop() is None:
                close()
            else:
                # A sync closer must not wait on this loop. Async cleanup
                # belongs in aclose(), which the branch above bridges.
                run_orm_blocking(close)
        else:
            await sync_to_async(close, thread_sensitive=True)()


async def _close_django_stream_response(response) -> None:
    """Release a rejected Django stream without signaling request completion."""
    iterator = getattr(response, "_iterator", None)
    cleanup_error = None
    try:
        if getattr(response, "is_async", False):
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                result = aclose()
                if inspect.isawaitable(result):
                    if in_lane_mode() and _get_running_loop() is None:
                        django_adapter._await_helper_result_on_bridge(result)
                    else:
                        await result
    except Exception as exc:
        # Cancellation is not caught here. Keep ordinary cleanup failures
        # visible as the cause of the unsupported-stream error.
        cleanup_error = exc
    finally:
        # A request lane owns the thread of the response. With no loop, run
        # its sync closers in this context. Under an active loop, run them here
        # too, with the loop hidden from Django's ORM guard.
        if in_lane_mode():
            if _get_running_loop() is None:
                django_adapter._close_response_resources(response)
            else:
                run_orm_blocking(django_adapter._close_response_resources, response)
        else:
            await sync_to_async(django_adapter._close_response_resources, thread_sensitive=True)(response)
    if cleanup_error is not None:
        raise TypeError("cannot return a file or a stream body") from cleanup_error


async def _response_from_middleware(response) -> Response:
    """Convert the final MiddlewareResponse to a Bolt Response."""
    headers: dict[str, str] = {}
    # RFC 9110: Connection can nominate additional fields that are local to
    # this connection and must not be forwarded by an intermediary.
    connection_tokens = {
        token.strip().lower() for token in response.headers.get("Connection", "").split(",") if token.strip()
    }
    # A response without a Content-Type stays without one: an empty media type
    # makes Rust send no Content-Type header.
    content_type = ""
    for name, value in response.headers.items():
        lower = name.lower()
        if lower in connection_tokens:
            continue
        if lower == "content-type":
            content_type = value
        elif lower not in _HOP_BY_HOP_HEADERS:
            headers[name] = value

    if getattr(response, "_body_kind", _BODY_BYTES) != _BODY_BYTES:
        # The wrapped body is an unstarted generator, whose cleanup does not run.
        # Close the Django response that it wraps, so a file is released now.
        try:
            source = getattr(response, "_stream_source", None)
            if source is not None:
                if not getattr(source, "_bolt_stream_cleanup_done", False):
                    await _close_django_stream_response(source)
            elif not getattr(response, "_stream_cleanup_done", False):
                # A preserved Bolt stream has no Django source, so close its iterator.
                await _close_stream_body(
                    getattr(response, "body", None),
                    original=getattr(response, "_bolt_original_content", None),
                )
        except Exception as cleanup_error:
            # Keep the public error stable while retaining the cleanup failure.
            # asyncio cancellation is a BaseException and deliberately propagates.
            raise TypeError("cannot return a file or a stream body") from cleanup_error
        raise TypeError("cannot return a file or a stream body")

    # A buffered response can still hide a stream source. The helper cannot
    # deliver it, so close it here instead of returning it unclosed.
    source = getattr(response, "_stream_source", None)
    if source is not None and not getattr(source, "_bolt_stream_cleanup_done", False):
        try:
            await _close_django_stream_response(source)
        except Exception as cleanup_error:
            raise TypeError("cannot return a file or a stream body") from cleanup_error

    # A 304 has no body (RFC 9110 §15.4.5). Actix writes the bytes that it
    # gets even though it encodes a 304 without a length, so they would
    # corrupt the next response of a keep-alive connection.
    result = Response(
        content=b"" if response.status_code == 304 else response.body,
        status_code=response.status_code,
        headers=headers,
        media_type=content_type,
    )
    raw_cookies = () if "set-cookie" in connection_tokens else (getattr(response, "_raw_cookies", ()) or ())
    for raw_cookie in raw_cookies:
        name, value, path, max_age, expires, domain, secure, httponly, samesite = raw_cookie
        result.set_cookie(
            name,
            value,
            max_age=max_age,
            expires=expires,
            path=path,
            domain=domain,
            secure=secure,
            httponly=httponly,
            # None means that the middleware omitted SameSite. `set_cookie`
            # defaults to "Lax", so False keeps the cookie as the middleware
            # built it.
            samesite=samesite or False,
        )
    return result


async def run_view_with_middleware(
    request,
    view: Callable[..., Any],
    *,
    middleware: Any = True,
    **kwargs: Any,
) -> Response:
    """Run ``view`` through Django middleware. Nothing to do with errors.

    ``view`` is any request-to-response callable. It receives a Django
    ``HttpRequest`` and any ``**kwargs`` forwarded here, and may be sync or
    async. ``view`` must NOT be a response class itself; wrap it in a
    ``def``/``async def`` that returns a response. It can return a Bolt
    ``Response``, a Bolt ``JSON``/``HTML``/``PlainText``/``Redirect``, a Django
    ``HttpResponse``, ``MiddlewareResponse``, or bytes. The returned value is
    converted and, if middleware is present, run through Django middleware.
    ``run_view_with_middleware`` always returns a plain Bolt ``Response``
    (HTTP status, Content-Type, body, headers, cookies preserved); it does not
    return a ``JSON``/``HTML`` instance. File or stream bodies are rejected
    with ``TypeError("cannot return a file or a stream body")``.

    ``middleware`` has the same meaning as elsewhere:
    ``True`` (default) reuses the originating ``BoltAPI``'s
    ``DjangoMiddlewareStack`` (read lazily via the ``_current_api`` ContextVar;
    NOT stored on ``request``); ``False`` or ``None`` runs no middleware; a
    ``DjangoMiddlewareStack`` uses that custom stack; a list of middleware
    classes or dotted paths builds a stack. No ``settings.MIDDLEWARE`` fallback;
    the middleware instances are reused, and the stack is not rebound. The
    middleware ``process_request`` /
    ``process_view`` / ``process_response`` hooks run around ``view`` in order,
    and a middleware may short-circuit or replace the response, as in Django.

    A CSRF secret that the middleware rotated follows the returned response.
    If you copy a rendered form or token into another response, return this
    response too, or copy its ``csrftoken`` cookie.

    The function stores nothing across calls.
    """
    # Reject before constructing or executing middleware: a sync view cannot
    # safely hop away from a request lane or run ORM work under asyncio.run().
    django_adapter._ensure_sync_view_lane_compatible(view)
    stack = _resolve_middleware(middleware)
    # async_to_sync runs this coroutine on another thread, where the lane's
    # thread-local state is not visible. Its context still says that the call
    # came from a request lane.
    from_lane = in_lane_mode() or in_lane_request_context()
    if stack is not None and stack._needs_lane and from_lane and not stack.supports_lane_dispatch:
        raise RuntimeError(
            "run_view_with_middleware() cannot run a middleware stack that requires an event loop "
            "on a request lane; use an async route without lane-bound synchronous middleware"
        )
    if stack is not None and stack._needs_lane and in_lane_mode() and _get_running_loop() is not None:
        raise RuntimeError(
            "run_view_with_middleware() cannot run synchronous Django middleware on a request lane "
            "while its event loop is active; call it from synchronous code with async_to_sync()"
        )
    # A synchronous call-only middleware drives its get_response coroutine
    # inline on the request lane. Even in a mixed compatibility chain, a
    # suspending helper view cannot cross that synchronous boundary. Hook-only
    # stacks have no such boundary and can await an async view.
    has_sync_call_only = stack is not None and any(
        not stack._has_hook_methods(cls) and not django_adapter._needs_event_loop(cls)
        for cls in stack.middleware_classes
    )
    if (
        stack is not None
        and stack._needs_lane
        and from_lane
        and has_sync_call_only
        and django_adapter._async_callable_may_suspend(view)
    ):
        raise RuntimeError(
            "run_view_with_middleware() cannot run an async view through synchronous Django middleware "
            "on a request lane; the lane drives the view inline and it may suspend. "
            "Use a synchronous view, or an async route without lane-bound synchronous middleware"
        )

    if stack is None:
        # Read the converter at call time: use_script_name() replaces it.
        # Keep helper state (including CSP nonce writes) and META mutations local.
        django_request = django_adapter._convert_request(request, state=dict(request.state), meta=dict(request.META))
        initial_csrf_secret = django_request.META.get("CSRF_COOKIE")
        initial_csrf_needs = bool(django_request.META.get("CSRF_COOKIE_NEEDS_UPDATE"))
        # No middleware is selected, so no template hook of the route around
        # the helper runs for this render. The outer context comes back after.
        hooks_token = DJANGO_HOOKS.set(None)
        try:
            response = await _call_view(view, django_request, kwargs)
            if isinstance(response, SimpleTemplateResponse):
                # The render can query the database, so it runs where the ORM can.
                response = run_orm_blocking(render_template_response, response)
        finally:
            DJANGO_HOOKS.reset(hooks_token)
        django_response = _to_django_response(response)
        csrf_secret = django_request.META.get("CSRF_COOKIE")
        if csrf_secret is not None and (
            csrf_secret != initial_csrf_secret or django_request.META.get("CSRF_COOKIE_NEEDS_UPDATE")
        ):
            # Put the secret on this response. The enclosing response phase
            # aligns its request with the cookie or the private header of the
            # selected response, so a discarded helper cannot overwrite it.
            django_adapter._ensure_csrf_cookie(django_request, django_response)
            base_needs = "1" if initial_csrf_needs else "0"
            django_response[django_adapter._CSRF_REFRESH_HEADER] = (
                f"{initial_csrf_secret or ''}:{base_needs}:{csrf_secret}"
            )
        return await _response_from_middleware(_to_bolt_response(django_response))

    return await _response_from_middleware(await stack.run_with_view(request, view, view_kwargs=kwargs))


async def render_template_with_middleware(
    request,
    template_name: str,
    *,
    context: dict[str, Any] | None = None,
    middleware: Any = True,
    using: str | None = None,
) -> Response:
    """Render a Django template through ``run_view_with_middleware``.

    Uses :func:`shortcuts.render`. The template is rendered with the
    middleware-modified Django ``HttpRequest`` inside the middleware chain, so
    session, user, messages and ``{% csrf_token %}`` work. Not error-specific.
    """

    def view(django_request):
        return render(django_request, template_name, context, using=using)

    return await run_view_with_middleware(request, view, middleware=middleware)


async def render_error_template(
    request,
    template_name: str,
    context: dict[str, Any] | None = None,
    *,
    error: BoltError | None = None,
    status: int | None = None,
    middleware: Any = True,
    using: str | None = None,
) -> Response:
    """Render an error page as a Django template, with Django middleware.

    The helper runs the Django middleware of the API around a view that renders
    the template with the same ``HttpRequest`` that the middleware changed. The
    page therefore gets the session, the user, the messages, the context
    processors and the CSRF/session cookies of a normal Django render.

    Args:
        request: The Bolt request that the error formatter received.
        template_name: The template to render.
        context: The template context. ``error`` is added when it is not there.
        error: The error, for the context and the default status.
        status: The status of the response. Defaults to ``error.status``.
        middleware: ``True`` (default) reuses the originating ``BoltAPI``'s
            ``DjangoMiddlewareStack``; if it has no Django middleware, no
            middleware runs. ``False`` or ``None`` for no middleware; a
            ``DjangoMiddlewareStack`` to use a custom stack; or a list of
            middleware classes or dotted paths. No ``settings.MIDDLEWARE``
            fallback; the middleware instances are reused, and nothing is
            rebound.
        using: The template engine, as in ``render_to_string()``.

    Returns:
        A Bolt ``Response`` for the formatter to return.

    This is an async helper, so the formatter must be an async callable. An
    error while the template or the middleware runs propagates to the formatter
    pipeline, which logs it and sends the default error response.
    """
    template_context = dict(context or {})
    if error is not None and "error" not in template_context:
        template_context["error"] = error
    if status is None:
        status = error.status if error is not None else 500

    view = _make_template_view(template_name, template_context, status, using)
    return await run_view_with_middleware(request, view, middleware=middleware)
