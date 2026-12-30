"""
Django middleware adapter for Django-Bolt.

Provides the DjangoMiddleware class that wraps Django middleware classes
to work with Django-Bolt's async middleware chain.

Performance considerations:
- Middleware instance is created ONCE at registration time (not per-request)
- Uses contextvars to bridge async call_next without per-request instantiation
- Conversion between Bolt Request and Django HttpRequest is lazy where possible
- Django request attributes are synced back only when needed
- Uses sync_to_async for Django operations that may touch the database
"""

from __future__ import annotations

import contextlib
import contextvars
import io
from asyncio.events import _get_running_loop
from collections.abc import Callable
from functools import partial
from inspect import isawaitable
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_to_bytes

import msgspec

from .. import async_orm
from .._core import RequestLane, populate_response_cookies
from .._template_response import DJANGO_HOOKS, HOOK_ERROR_ATTR, render_template_response
from ..concurrency import drive_on_lane, in_lane_mode, run_orm_blocking
from ..exceptions import HTTPException, ValidationException
from ..middleware_response import (
    _BODY_BYTES,
    _BODY_FILE,
    _BODY_STREAM,
    MiddlewareResponse,
    _response_type_content_type,
    _split_content_type_headers,
)
from ..responses import StreamingResponse
from ..serialization import _BOLT_RESPONSE_TYPES, django_cookie_tuples, serialize_bolt_response

try:
    from asgiref.sync import (
        SyncToAsync,
        ThreadSensitiveContext,
        async_to_sync,
        iscoroutinefunction,
        markcoroutinefunction,
        sync_to_async,
    )
    from django.conf import settings as django_settings
    from django.core.exceptions import BadRequest, SuspiciousOperation
    from django.db import connections
    from django.http import HttpRequest, HttpResponse, QueryDict
    from django.http.multipartparser import MultiPartParserError
    from django.template.response import SimpleTemplateResponse
    from django.utils.deprecation import MiddlewareMixin
    from django.utils.encoding import repercent_broken_unicode
    from django.utils.functional import LazyObject, cached_property, empty
    from django.utils.module_loading import import_string

    class _BoltHttpRequest(HttpRequest):
        """The Django request that a Django middleware gets on a Bolt route.

        It reads POST and FILES on first use, as WSGIRequest does. The base class
        sets both to empty values. A multipart form needs a parse.
        """

        __slots__ = ("_bolt_state",)

        def __init__(self, state: dict[str, Any]):
            # Like WSGIRequest, skip HttpRequest's empty GET, POST, FILES,
            # COOKIES and META. _to_django_request fills the request directly
            # and the properties below parse POST and FILES on first access.
            self._bolt_state = state
            self.resolver_match = None
            self._read_started = False

        # Each stack can create its own HttpRequest. Share Django's lazy nonce
        # through Bolt state without scanning for it on every middleware hop.
        @property
        def _csp_nonce(self):
            try:
                return self._bolt_state["_csp_nonce"]
            except KeyError:
                raise AttributeError("_csp_nonce") from None

        @_csp_nonce.setter
        def _csp_nonce(self, value):
            self._bolt_state["_csp_nonce"] = value

        @_csp_nonce.deleter
        def _csp_nonce(self):
            try:
                del self._bolt_state["_csp_nonce"]
            except KeyError:
                raise AttributeError("_csp_nonce") from None

        def _get_scheme(self) -> str:
            # The scheme of the Bolt request, as WSGIRequest reads it from the
            # server. Django applies SECURE_PROXY_SSL_HEADER on top of it.
            return self.META["wsgi.url_scheme"]

        # Django maps these two errors to a 400 response. Bolt maps SuspiciousOperation to 400.
        def _set_content_type_params(self, meta):
            try:
                super()._set_content_type_params(meta)
            except BadRequest as exc:
                raise SuspiciousOperation(str(exc)) from exc

        def _load_post_and_files(self):
            try:
                super()._load_post_and_files()
            except (BadRequest, MultiPartParserError) as exc:
                raise SuspiciousOperation(str(exc)) from exc

        def _get_post(self):
            if not hasattr(self, "_post"):
                self._load_post_and_files()
            return self._post

        def _set_post(self, post):
            self._post = post

        def _get_files(self):
            if not hasattr(self, "_files"):
                self._load_post_and_files()
            return self._files

        def _set_files(self, files):
            self._files = files

        POST = property(_get_post, _set_post)
        FILES = property(_get_files, _set_files)

    class _StreamedBodyHttpRequest(_BoltHttpRequest):
        """The Django request of a route that reads ``request.stream()``.

        The first read of the body here loads it into memory. The handler then
        gets it as one chunk.
        """

        def __init__(self, request: Request):
            super().__init__(request.state)
            # Not the Bolt request: its state can refer to this object, and the
            # garbage collector does not see a cycle through the Bolt request.
            self._bolt_stream = request.stream()

        @cached_property
        def _body(self) -> bytes:
            return self._bolt_stream._load()

        @cached_property
        def _stream(self) -> io.BytesIO:
            return io.BytesIO(self._body)

    DJANGO_AVAILABLE = True
except ImportError:
    DJANGO_AVAILABLE = False
    django_settings = None
    connections = None
    _BoltHttpRequest = None
    _StreamedBodyHttpRequest = None
    cached_property = None
    async_to_sync = None
    ThreadSensitiveContext = None
    SyncToAsync = None
    HttpRequest = None
    repercent_broken_unicode = None
    HttpResponse = None
    SimpleTemplateResponse = None
    QueryDict = None
    import_string = None
    MiddlewareMixin = None
    sync_to_async = None
    iscoroutinefunction = None
    markcoroutinefunction = None
    LazyObject = None
    empty = None

# Lazy singleton for empty QueryDict - avoids requiring Django settings at import time
_EMPTY_QUERYDICT = None


def _get_empty_querydict():
    """Get the empty QueryDict singleton, creating it lazily on first access."""
    global _EMPTY_QUERYDICT
    if _EMPTY_QUERYDICT is None:
        _EMPTY_QUERYDICT = QueryDict()
    return _EMPTY_QUERYDICT


if TYPE_CHECKING:
    from ..request import Request
    from ..responses import Response


# Context variable to hold per-request state for the get_response bridge
# This allows middleware instances to be created once at startup while
# still having access to the correct call_next at request time
_request_context: contextvars.ContextVar[dict] = contextvars.ContextVar("_django_middleware_request_context")

_PRESERVED_BODY_ATTR = "_bolt_preserved_body"
_PRESERVED_BODY_KIND_ATTR = "_bolt_preserved_body_kind"
_PRESERVED_BODY_KINDS = frozenset((_BODY_FILE, _BODY_STREAM))
_REBUILT_BODY_HEADER_NAMES = frozenset(("content-length", "transfer-encoding"))
# Attributes that HttpRequest.__init__ sets, and those that Bolt copies by name.
# All other public attributes come from middleware and go to request.state.
# This is a literal set: HttpRequest() needs configured settings, and
# nanodjango imports this module before it configures them.
_STANDARD_REQUEST_ATTRS = frozenset(
    (
        "GET",
        "POST",
        "COOKIES",
        "META",
        "FILES",
        "path",
        "path_info",
        "method",
        "resolver_match",
        "content_type",
        "content_params",
        # cached_property values land in __dict__ after the first read.
        "headers",
        "accepted_types",
        "accepted_types_by_precedence",
        "user",
        "auser",
        "session",
        "csrf_processing_done",
        "csrf_cookie_needs_reset",
    )
)


async def _run_request_affine(call: Callable, request: Request, *, allow_loop_reads: bool = False) -> Response:
    """Run ``call`` with one request-owned thread for its sync work."""
    # This is the boundary of Django's ASGI handler (ThreadSensitiveContext).
    # The request takes a Rust lane at its first sync call (see lane.rs).
    # A lane or an outer Django wrapper that owns the thread gets no nested context.
    if in_lane_mode() or SyncToAsync.thread_sensitive_context.get(None) is not None:
        return await call(request)
    context = ThreadSensitiveContext()
    lane = RequestLane()
    SyncToAsync.context_to_thread_executor[context] = lane
    token = SyncToAsync.thread_sensitive_context.set(context)
    loop_reads_token = async_orm.allow_loop_reads() if allow_loop_reads else None
    try:
        return await call(request)
    finally:
        if loop_reads_token is not None:
            async_orm.reset_allow_loop_reads(loop_reads_token)
        SyncToAsync.thread_sensitive_context.reset(token)
        del SyncToAsync.context_to_thread_executor[context]
        lane.release()


def _clear_djdt_loggers() -> None:
    """Clear Django Debug Toolbar's SQL logger on every initialized connection of the calling thread."""
    for conn in connections.all(initialized_only=True):
        if hasattr(conn, "_djdt_logger"):
            conn._djdt_logger = None


def _on_djdt_toolbar_created(sender: Any, toolbar: Any, **kwargs: Any) -> None:
    """Bind the request's Debug Toolbar SQLPanel so loop reads record into it."""
    panel = toolbar._panels.get("SQLPanel")
    if panel is not None and panel.enabled:
        async_orm.set_djdt_sql_panel(panel)


def _install_djdt_hooks(instance: Any) -> None:
    """Wire one async ``DebugToolbarMiddleware`` instance so loop reads stay on WorkerLoop.

    - Connects ``DebugToolbar._created`` once so each request's ``SQLPanel`` is
      bound to the request's ``ContextVar`` for ``async_orm``.
    - Wraps ``instance._postprocess`` so it clears ``_djdt_logger`` on the lane
      and runs stats generation (including ``RequestPanel``'s sync
      ``dict(request.session)``) on the request lane via ``run_orm_blocking``.
    """
    from debug_toolbar.toolbar import DebugToolbar  # noqa: PLC0415

    async_orm.enable_debug_toolbar()
    DebugToolbar._created.connect(_on_djdt_toolbar_created, dispatch_uid="django_bolt.djdt_sql_panel")

    orig_postprocess = instance._postprocess

    def _postprocess_on_lane(req: HttpRequest, resp: HttpResponse, toolbar: Any) -> HttpResponse:
        _clear_djdt_loggers()
        return orig_postprocess(req, resp, toolbar)

    instance._postprocess = partial(run_orm_blocking, _postprocess_on_lane)


async def _call_djdt(instance: Any, django_request: HttpRequest) -> HttpResponse:
    """Run ``DebugToolbarMiddleware.__acall__`` on WorkerLoop and clean up per-request SQLPanel state."""
    token = async_orm.set_djdt_sql_panel(None)
    try:
        return await instance(django_request)
    except BaseException:
        # On an unhandled exception, ``_postprocess`` did not run to clear the lane logger.
        if async_orm._djdt_sql_panel.get() is not None:
            await sync_to_async(_clear_djdt_loggers, thread_sensitive=True)()
        raise
    finally:
        async_orm.reset_djdt_sql_panel(token)


class DjangoMiddleware:
    """
    Wraps a Django middleware class to work with Django-Bolt.

    Follows Django's middleware pattern:
    - __init__(get_response): Called ONCE when middleware chain is built
    - __call__(request): Called for each request

    Supports both old-style (process_request/process_response) and
    new-style (callable) Django middleware patterns.

    Performance:
        - Middleware instance is created when chain is built (not per-request)
        - Request conversion is done once per middleware in the chain
        - Uses sync_to_async for database operations

    Examples:
        # Wrap Django's built-in middleware
        from django.contrib.auth.middleware import AuthenticationMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware

        api = BoltAPI(
            middleware=[
                DjangoMiddleware(SessionMiddleware),
                DjangoMiddleware(AuthenticationMiddleware),
            ]
        )

        # Wrap by import path string
        api = BoltAPI(
            middleware=[
                DjangoMiddleware("django.contrib.sessions.middleware.SessionMiddleware"),
                DjangoMiddleware("myapp.middleware.CustomMiddleware"),
            ]
        )

    Note:
        Order matters! Django middlewares should be in the same order as
        they would be in Django's MIDDLEWARE setting.
    """

    __slots__ = (
        "middleware_class",
        "init_kwargs",
        "get_response",
        "_middleware_instance",
        "_middleware_is_async",
        "_sync_call_override",
        "_lane_instance",
        "_hooks",  # The layer hooks of the instance for the loop, or None. See _pack_hooks.
        "_lane_hooks",  # The same for the lane instance
        "_needs_lane",
        "_allow_loop_reads_with_lane",
        "_is_djdt",
        "_direct_loop_hooks",  # (process_request, process_response, response_may_block, response_async, get_response_bridge)
    )

    def __init__(self, middleware_class_or_get_response: type | str | Callable, **init_kwargs: Any):
        """
        Initialize the Django middleware wrapper.

        This can be called in two ways:
        1. DjangoMiddleware(SomeMiddlewareClass) - stores the class for later instantiation
        2. DjangoMiddleware(get_response) - called by chain building, instantiates the middleware

        Args:
            middleware_class_or_get_response: Django middleware class, import path string,
                or get_response callable (when called during chain building)
            **init_kwargs: Additional kwargs passed to middleware __init__
        """
        if not DJANGO_AVAILABLE:
            raise ImportError("Django is required to use DjangoMiddleware. Install Django with: pip install django")

        # Check if this is chain building call (get_response is a callable)
        # vs initial configuration (middleware_class is a type or string)
        is_get_response_callable = callable(middleware_class_or_get_response) and not isinstance(
            middleware_class_or_get_response, (type, str)
        )
        if is_get_response_callable:
            raise TypeError(
                "DjangoMiddleware must be configured with a middleware class before being used in a chain. "
                "Use DjangoMiddleware(SomeMiddlewareClass) to create a wrapper."
            )

        # Store middleware class for later instantiation
        if isinstance(middleware_class_or_get_response, str):
            self.middleware_class = import_string(middleware_class_or_get_response)
        else:
            self.middleware_class = middleware_class_or_get_response
        _check_capabilities(self.middleware_class)

        self.init_kwargs = init_kwargs
        self.get_response = None
        self._middleware_instance = None
        self._middleware_is_async = None
        self._sync_call_override = False
        self._lane_instance = None
        self._hooks = None
        self._lane_hooks = None
        self._is_djdt = _is_debug_toolbar_middleware(self.middleware_class)
        self._needs_lane = _middleware_needs_lane(self.middleware_class)
        self._allow_loop_reads_with_lane = self._needs_lane and self._is_djdt
        self._direct_loop_hooks = None

    def clone(self) -> DjangoMiddleware:
        """Create an uninitialized copy for per-route chains."""
        return DjangoMiddleware(self.middleware_class, **self.init_kwargs)

    def _create_middleware_instance(self, get_response: Callable) -> None:
        """
        Create the wrapped Django middleware instance.

        Called during chain building when get_response is available.

        Key insight: Django's MiddlewareMixin (used by most middleware) detects
        whether get_response is async and adapts accordingly. By providing an
        async get_response, we enable the middleware to run in async mode,
        avoiding the need for sync_to_async/async_to_sync bridging.
        """
        self.get_response = get_response

        # Create an ASYNC get_response bridge that converts between Bolt and Django
        # This allows Django middleware using MiddlewareMixin to run in async mode
        async def get_response_bridge(django_request: HttpRequest) -> HttpResponse:
            """
            Async get_response for Django middleware.

            Django's MiddlewareMixin detects this is async and uses __acall__,
            which simply awaits get_response - no thread pool overhead.
            """
            try:
                ctx = _request_context.get()
            except LookupError as e:
                raise RuntimeError(
                    "Request context not set. This usually means the middleware chain "
                    "was not properly initialized or a request is being processed outside "
                    "the normal request flow."
                ) from e

            bolt_request = ctx["bolt_request"]

            # Copy the middleware attributes before the handler reads them.
            _sync_request_attributes(django_request, bolt_request)

            # __call__ does not run process_view. Django's handler runs it, so the bridge runs it.
            if view_hook is not None and (callback := _view_callback(bolt_request)) is not None:
                if view_hook is raw_view_hook:
                    response = view_hook(django_request, callback, _EMPTY_TUPLE, _EMPTY_DICT)
                else:
                    response = await view_hook(django_request, callback, _EMPTY_TUPLE, _EMPTY_DICT)
                if response is not None:
                    return _render_view_response(response)
                # process_view can set request attributes for the handler.
                _sync_request_attributes(django_request, bolt_request)

            # Await the async get_response directly - no bridging needed
            try:
                bolt_resp = await self.get_response(bolt_request)
            except Exception as exc:
                return await _answer_exception(bolt_request, exc)
            return _to_django_response(bolt_resp)

        # Mark the bridge as a coroutine function so Django's MiddlewareMixin
        # detects it as async and enables async_mode
        markcoroutinefunction(get_response_bridge)

        if not getattr(self.middleware_class, "async_capable", False):
            # Django gives a middleware that is not async-capable a sync get_response.
            # Such a middleware runs on the lane, with no event loop, and must get a
            # response there. A factory with no flags can still return an async
            # function, which calls this bridge on the loop and awaits the coroutine.
            get_response_async = get_response_bridge

            def get_response_bridge(django_request: HttpRequest) -> HttpResponse:
                if _get_running_loop() is None:
                    return async_to_sync(get_response_async)(django_request)
                return get_response_async(django_request)

            markcoroutinefunction(get_response_bridge)

        # Create middleware instance with the bridge
        self._middleware_instance = self.middleware_class(get_response_bridge, **self.init_kwargs)
        if self._is_djdt:
            _install_djdt_hooks(self._middleware_instance)
        # The bridge above reads these hooks. A third-party hook can block, so it
        # runs on the thread of the request, as in DjangoMiddlewareStack.
        raw_view_hook = getattr(self._middleware_instance, "process_view", None)
        view_hook = raw_view_hook
        if raw_view_hook is not None and _reads_form_on_loop(self.middleware_class):
            view_hook = _csrf_view_hook(raw_view_hook, thread_sensitive=self._needs_lane)
        elif raw_view_hook is not None and not _is_loop_safe_hook_class(self.middleware_class):
            view_hook = sync_to_async(raw_view_hook, thread_sensitive=self._needs_lane)
        self._hooks = _pack_hooks(
            _exception_hook_pairs(self._middleware_instance, self.middleware_class, thread_sensitive=self._needs_lane),
            _template_hooks(self._middleware_instance),
        )

        # Check if the middleware instance is async-capable
        # MiddlewareMixin sets this when get_response is async
        # NOTE: We no longer check for "old-style" (process_request/process_response)
        # because MiddlewareMixin already handles these methods correctly in __acall__
        # by wrapping them in sync_to_async. Doing it ourselves causes double-wrapping
        # and severe performance degradation.
        # ``sync_capable`` is the flag that Django reads for a class or a factory.
        # ``middleware_class`` can be a factory, so look at the instance that it returns too.
        sync_capable = getattr(self.middleware_class, "sync_capable", True) and getattr(
            type(self._middleware_instance), "sync_capable", True
        )
        # An async-only middleware needs the event loop. Its ``__call__`` can be a
        # plain function that returns an awaitable, for example a Future.
        self._middleware_is_async = iscoroutinefunction(self._middleware_instance) or not sync_capable
        # MiddlewareMixin marks each instance as async. A sync-capable subclass with
        # its own sync ``__call__`` must run on the thread of the request. Its result
        # is a response, or an awaitable such as the coroutine of ``super().__call__``.
        instance_call = type(self._middleware_instance).__call__
        self._sync_call_override = (
            sync_capable
            and isinstance(self._middleware_instance, MiddlewareMixin)
            and instance_call is not MiddlewareMixin.__call__
            and not iscoroutinefunction(instance_call)
        )
        # Loop-safe built-in and contrib MiddlewareMixin classes (Security, Common,
        # Csrf, Session, Auth, Message, etc.) would otherwise pay two sync_to_async
        # hops inside MiddlewareMixin.__acall__. Run their pure-CPU hooks directly
        # on the event loop, and offload process_response only when it may block.
        self._direct_loop_hooks = None
        if (
            isinstance(self._middleware_instance, MiddlewareMixin)
            and not self._sync_call_override
            and getattr(type(self._middleware_instance), "__acall__", None) is MiddlewareMixin.__acall__
            and _is_loop_safe_hook_class(self.middleware_class)
        ):
            raw_req = getattr(self._middleware_instance, "process_request", None)
            raw_resp = getattr(self._middleware_instance, "process_response", None)
            blocker = _contrib_response_blocker(self.middleware_class)
            resp_async = (
                sync_to_async(raw_resp, thread_sensitive=self._needs_lane)
                if raw_resp is not None and blocker is not None
                else None
            )
            self._direct_loop_hooks = (raw_req, raw_resp, blocker, resp_async, get_response_bridge)

        if self.supports_lane_dispatch:
            # A lane has no event loop. It uses a second instance in sync mode,
            # which is the mode that Django uses under WSGI.
            def lane_get_response(django_request: HttpRequest) -> HttpResponse:
                ctx = _request_context.get()
                bolt_request = ctx["bolt_request"]
                _sync_request_attributes(django_request, bolt_request)
                if lane_view_hook is not None and (callback := _view_callback(bolt_request)) is not None:
                    response = lane_view_hook(django_request, callback, _EMPTY_TUPLE, _EMPTY_DICT)
                    if response is not None:
                        return _render_view_response(response)
                    # process_view can set request attributes for the handler.
                    _sync_request_attributes(django_request, bolt_request)
                try:
                    bolt_resp = drive_on_lane(self.get_response(bolt_request))
                except Exception as exc:
                    return _answer_exception_sync(bolt_request, exc)
                return _to_django_response(bolt_resp)

            self._lane_instance = self.middleware_class(lane_get_response, **self.init_kwargs)
            lane_view_hook = getattr(self._lane_instance, "process_view", None)
            self._lane_hooks = _pack_hooks(
                _exception_hook_pairs(self._lane_instance, self.middleware_class),
                _template_hooks(self._lane_instance),
            )

    @property
    def supports_lane_dispatch(self) -> bool:
        """Whether a lane can run this middleware in sync mode, with no event loop."""
        middleware_class = self.middleware_class
        return (
            isinstance(middleware_class, type)
            and getattr(middleware_class, "sync_capable", True)
            and not iscoroutinefunction(middleware_class.__call__)
            # A subclass can put logic in ``__acall__``, which sync mode does not run.
            and (
                self._is_djdt
                or getattr(middleware_class, "__acall__", MiddlewareMixin.__acall__) is MiddlewareMixin.__acall__
            )
        )

    async def __call__(self, request: Request) -> Response:
        """Run the Django middleware, using a request lane only when needed."""
        if not self._needs_lane:
            return await self._call(request)
        return await _run_request_affine(self._call, request, allow_loop_reads=self._allow_loop_reads_with_lane)

    async def _call(self, request: Request) -> Response:
        """
        Process request through the Django middleware.

        Follows Django's middleware pattern where __call__(request) processes
        the request and returns a response.
        """
        if self._middleware_instance is None:
            raise RuntimeError(
                "DjangoMiddleware was not properly initialized. "
                "The middleware chain must be built before processing requests."
            )

        # Check if we already have a Django request in context (from outer middleware)
        # This ensures session, user, etc. set by outer middleware are preserved
        existing_ctx = None
        with contextlib.suppress(LookupError):
            existing_ctx = _request_context.get()

        if existing_ctx and "django_request" in existing_ctx:
            # Reuse existing Django request (preserves session, user, etc.)
            django_request = existing_ctx["django_request"]
            token = None
        else:
            # First Django middleware in chain - create new Django request
            django_request = _convert_request(request)

            # Set up per-request context for the get_response bridge
            ctx = {
                "bolt_request": request,
                "django_request": django_request,
            }
            token = _request_context.set(ctx)

        # An inner Django middleware and the render of a TemplateResponse call
        # process_exception and process_template_response of this one, as Django does.
        hooks = self._hooks
        if hooks is not None:
            own_hooks = self._lane_hooks if in_lane_mode() else hooks
            hooks_token = DJANGO_HOOKS.set((own_hooks, django_request, DJANGO_HOOKS.get()))

        try:
            if in_lane_mode():
                django_response = self._lane_instance(django_request)
            elif self._direct_loop_hooks is not None:
                raw_req, raw_resp, blocker, resp_async, bridge = self._direct_loop_hooks
                django_response = raw_req(django_request) if raw_req is not None else None
                if django_response is None:
                    django_response = await bridge(django_request)
                if raw_resp is not None:
                    if resp_async is not None and blocker(django_request, django_response):
                        django_response = await resp_async(django_request, django_response)
                    else:
                        django_response = raw_resp(django_request, django_response)
            elif self._is_djdt:
                django_response = await _call_djdt(self._middleware_instance, django_request)
            elif self._sync_call_override:
                # The bound method has no coroutine mark, where the instance has one.
                django_response = await sync_to_async(
                    self._middleware_instance.__call__, thread_sensitive=self._needs_lane
                )(django_request)
                if isawaitable(django_response):
                    django_response = await django_response
            elif self._middleware_is_async:
                # Async-capable middleware (e.g., using MiddlewareMixin with async get_response)
                # MiddlewareMixin.__acall__ handles process_request/process_response internally
                # by wrapping them in sync_to_async - we don't need to do it ourselves.
                # An async-only middleware can return any awaitable, a Future included.
                django_response = await self._middleware_instance(django_request)
            else:
                # Sync middleware without async support - run in thread pool
                django_response = await sync_to_async(self._middleware_instance, thread_sensitive=self._needs_lane)(
                    django_request
                )
            return _to_bolt_response(django_response)
        finally:
            if hooks is not None:
                DJANGO_HOOKS.reset(hooks_token)
            if token is not None:
                _request_context.reset(token)

    def __repr__(self) -> str:
        return f"DjangoMiddleware({self.middleware_class.__name__})"


# No-op get_response for hook-based middleware instances
# Hook-based middleware only use process_request/process_response, never call get_response
def _noop_get_response(request):
    """Placeholder get_response for hook-based middleware that never gets called."""
    raise RuntimeError("Hook-based middleware should not call get_response")


# Bolt answers these exceptions with the response that they describe.
# They are responses of the API, not errors for ``process_exception``.
_RESPONSE_EXCEPTIONS = (HTTPException, ValidationException, msgspec.ValidationError)


def _exception_hook_pairs(instance: Any, middleware_class: type, *, thread_sensitive: bool = True) -> tuple:
    """Return ``((raw, hook),)`` for process_exception of ``instance``, or ``()``.

    ``hook`` is the form for the event loop. A third-party hook can block, so
    there it runs on the thread of the request.
    """
    raw = getattr(instance, "process_exception", None)
    if raw is None:
        return ()
    if _is_loop_safe_hook_class(middleware_class):
        return ((raw, raw),)
    return ((raw, sync_to_async(raw, thread_sensitive=thread_sensitive)),)


def _template_hooks(instance: Any) -> tuple:
    """Return ``(process_template_response,)`` of ``instance``, or ().

    As in Django under WSGI, an async hook runs through ``async_to_sync``.
    """
    hook = getattr(instance, "process_template_response", None)
    if hook is None:
        return ()
    return (async_to_sync(hook) if iscoroutinefunction(hook) else hook,)


def _pack_hooks(exception_pairs: tuple, template_hooks: tuple) -> tuple | None:
    """Return ``(exception_pairs, template_hooks)`` for ``DJANGO_HOOKS``, or None if both are empty."""
    if exception_pairs or template_hooks:
        return (exception_pairs, template_hooks)
    return None


def _render_view_response(response: HttpResponse) -> HttpResponse:
    """Return the response of process_view or process_exception, rendered if it is a TemplateResponse.

    Django renders such a response as a response of the handler. This function
    runs only when a hook answers the request.
    """
    if isinstance(response, SimpleTemplateResponse):
        return run_orm_blocking(render_template_response, response)
    return response


def _answer_exception_sync(request: Request, exception: Exception) -> HttpResponse:
    """Return the response for an exception of the handler, on the thread of the request.

    Django calls ``process_exception`` of each middleware, the last one first.
    The first response wins. With no response, the exception becomes the error
    response of the API here, at the innermost point of the chain. Thus
    ``process_response`` of each middleware gets it.
    """
    if not isinstance(exception, _RESPONSE_EXCEPTIONS) and not hasattr(exception, HOOK_ERROR_ATTR):
        layer = DJANGO_HOOKS.get()
        while layer is not None:
            (hooks, _), django_request, layer = layer
            for raw, _ in hooks:
                response = raw(django_request, exception)
                if response is not None:
                    return _render_view_response(response)
    return _to_django_response(_error_response(request, exception))


async def _answer_exception(request: Request, exception: Exception) -> HttpResponse:
    """The form of ``_answer_exception_sync`` for the event loop."""
    if not isinstance(exception, _RESPONSE_EXCEPTIONS) and not hasattr(exception, HOOK_ERROR_ATTR):
        inline = in_lane_mode()
        layer = DJANGO_HOOKS.get()
        while layer is not None:
            (hooks, _), django_request, layer = layer
            for raw, hook in hooks:
                if inline or hook is raw:
                    response = raw(django_request, exception)
                else:
                    response = await hook(django_request, exception)
                if response is not None:
                    return _render_view_response(response)
    # An async formatter that can suspend is awaited here. On a lane, its sync call waits.
    on_loop = request.state["_route_meta"]["_chain_error_response_on_loop"]
    if on_loop is None or in_lane_mode():
        return _to_django_response(_error_response(request, exception))
    return _to_django_response(await on_loop(exception, request))


def _error_response(request: Request, exception: Exception) -> MiddlewareResponse:
    """Return the error response of the API for an exception of the handler.

    Django makes the error response at the innermost point of the chain. Thus
    ``process_response`` of each middleware gets it, for example to save the
    session or to add a header. This call does not suspend, so it stays on a lane.
    """
    return request.state["_route_meta"]["_chain_error_response"](exception, request)


def _view_callback(request: Request) -> Callable | None:
    """Return the view that ``process_view`` gets: the route handler, as Django gives the view.

    A request that Rust answers has no view (None), because no view runs for it.
    Thus no ``process_view`` runs, and ``CsrfViewMiddleware`` does not read its empty body.

    Django middleware reads the flags of view decorators on it, for example
    ``csrf_exempt`` (CsrfViewMiddleware) and ``login_required`` (LoginRequiredMiddleware).
    """
    meta = request.state["_route_meta"]
    if meta["_takes_rust_answer"] and request._rust_answer is not None:
        return None
    return meta["view_func"]


# Module-level constants to avoid allocation on hot path
_EMPTY_TUPLE: tuple = ()
_EMPTY_DICT: dict = {}


# Known-safe Django middleware modules that don't do blocking I/O in hooks
# These get the fast path (direct calls without sync_to_async)
_DJANGO_SAFE_MIDDLEWARE_PREFIXES = frozenset(
    [
        "django.middleware.",  # security, common, csrf, clickjacking, gzip, locale, http
        "django.contrib.flatpages.",  # FlatpageFallbackMiddleware
        "django.contrib.redirects.",  # RedirectFallbackMiddleware
        "django.contrib.sites.",  # CurrentSiteMiddleware
        "django.contrib.admindocs.",  # XViewMiddleware
    ]
)

# Standard Django contrib middleware whose process_request is pure CPU and whose
# process_response only touches storage/DB when mutated on that request.
# Matched by exact (module, name) so user subclasses with custom blocking code
# keep the conservative third-party lane path.
_LOOP_SAFE_CONTRIB_CLASSES = frozenset(
    (
        ("django.contrib.sessions.middleware", "SessionMiddleware"),
        ("django.contrib.auth.middleware", "AuthenticationMiddleware"),
        ("django.contrib.messages.middleware", "MessageMiddleware"),
    )
)


def _session_response_may_block(django_request: HttpRequest, django_response: HttpResponse) -> bool:
    """Return True when ``SessionMiddleware.process_response`` will call ``session.save()``."""
    if django_response.status_code >= 500:
        return False
    session = getattr(django_request, "session", None)
    if session is None:
        return False
    try:
        return bool((session.modified or django_settings.SESSION_SAVE_EVERY_REQUEST) and not session.is_empty())
    except AttributeError:
        return False


def _messages_response_may_block(django_request: HttpRequest, django_response: HttpResponse) -> bool:
    """Return True when ``MessageMiddleware.process_response`` may touch session storage."""
    messages = getattr(django_request, "_messages", None)
    if messages is None:
        return False
    return bool(getattr(messages, "used", False) or getattr(messages, "added_new", False))


def _is_django_builtin_middleware(middleware_class: type) -> bool:
    """Check if middleware is a known-safe Django built-in.

    Django's built-in middleware hooks (process_request/process_response) are
    designed to be fast and non-blocking. They only do:
    - Set attributes (request.session, request.user)
    - Check headers
    - Manipulate cookies

    Third-party middleware might do blocking I/O (database queries, HTTP calls)
    in their hooks, so we need to use sync_to_async for safety.
    """
    module = middleware_class.__module__
    return any(module.startswith(prefix) for prefix in _DJANGO_SAFE_MIDDLEWARE_PREFIXES)


def _is_loop_safe_contrib_middleware(middleware_class: Any) -> bool:
    """Return True for exact built-in Session/Authentication/Message middleware classes."""
    return (
        isinstance(middleware_class, type)
        and (middleware_class.__module__, middleware_class.__name__) in _LOOP_SAFE_CONTRIB_CLASSES
        and middleware_class.__qualname__ == middleware_class.__name__
    )


def _contrib_response_blocker(middleware_class: Any) -> Callable[[HttpRequest, HttpResponse], bool] | None:
    """Return the predicate for when a loop-safe contrib middleware's ``process_response`` may block."""
    if not _is_loop_safe_contrib_middleware(middleware_class):
        return None
    name = middleware_class.__name__
    if name == "SessionMiddleware":
        return _session_response_may_block
    if name == "MessageMiddleware":
        return _messages_response_may_block
    return None


def _is_loop_safe_hook_class(middleware_class: Any) -> bool:
    """Return True when a hook-based middleware's request phase runs directly on WorkerLoop."""
    return isinstance(middleware_class, type) and (
        _is_django_builtin_middleware(middleware_class) or _is_loop_safe_contrib_middleware(middleware_class)
    )


def _reads_form_on_loop(middleware_class: Any) -> bool:
    """Return True for Django's ``CsrfViewMiddleware``.

    It is the only middleware that reads ``request.POST`` in a hook that runs on
    the event loop. A subclass of a project runs on the thread of the request.
    """
    return (
        isinstance(middleware_class, type)
        and middleware_class.__module__ == "django.middleware.csrf"
        and middleware_class.__name__ == "CsrfViewMiddleware"
    )


def _csrf_view_hook(process_view: Callable, *, thread_sensitive: bool) -> Callable:
    """Return the async form of ``CsrfViewMiddleware.process_view``.

    A read of the token in a streamed form waits for the client. The event loop
    cannot wait, so the hook then runs on a thread.
    """
    process_view_async = sync_to_async(process_view, thread_sensitive=thread_sensitive)

    async def view_hook(django_request: HttpRequest, *args: Any) -> HttpResponse | None:
        if type(django_request) is _StreamedBodyHttpRequest:
            return await process_view_async(django_request, *args)
        return process_view(django_request, *args)

    return view_hook


def _is_debug_toolbar_middleware(middleware_class: Any) -> bool:
    """Return True for ``debug_toolbar.middleware.DebugToolbarMiddleware``."""
    return (
        isinstance(middleware_class, type)
        and middleware_class.__module__ == "debug_toolbar.middleware"
        and middleware_class.__name__ == "DebugToolbarMiddleware"
    )


def _is_async_only_middleware(middleware: Any) -> bool:
    """Return True when Django marks this middleware as async-only (never uses a lane)."""
    return not getattr(middleware, "sync_capable", True) and getattr(middleware, "async_capable", False)


def _middleware_needs_lane(middleware: Any) -> bool:
    """Return True when a Django middleware requires a request-affine lane thread.

    Built-in Django middleware, Session/Auth/Message middleware, and async-only
    middleware run on WorkerLoop with no lane so ``BOLT_ASYNC_ORM_ON_LOOP`` stays active.
    """
    if _is_async_only_middleware(middleware):
        return False
    return not _is_loop_safe_hook_class(middleware)


def _check_capabilities(middleware: Any) -> None:
    """Reject a middleware that can run in no mode, as Django does at load."""
    if not getattr(middleware, "sync_capable", True) and not getattr(middleware, "async_capable", False):
        name = getattr(middleware, "__qualname__", repr(middleware))
        raise RuntimeError(f"Middleware {name} must have at least one of sync_capable/async_capable set to True.")


def _needs_event_loop(middleware: Any) -> bool:
    """Whether a middleware class or factory must run on the event loop.

    ``sync_capable`` is the flag that Django reads for a class or a factory.
    A class with an async ``__call__`` can await, so it needs the loop too.
    """
    return not getattr(middleware, "sync_capable", True) or (
        isinstance(middleware, type) and iscoroutinefunction(middleware.__call__)
    )


class DjangoMiddlewareStack:
    """
    Wraps MULTIPLE Django middleware classes into a SINGLE Bolt middleware.

    HYBRID OPTIMIZATION with SAFETY:
    Middleware is categorized into three groups:

    1. **Django built-in hook-based middleware**:
       Called DIRECTLY without any thread pool overhead. This is the fast path.
       Safe because Django's built-in hooks don't do blocking I/O.

    2. **Third-party hook-based middleware**:
       Wrapped in sync_to_async(thread_sensitive=True) for safety.
       Third-party middleware might do database queries or HTTP calls in hooks.

    3. **__call__-only middleware** (only overrides __call__):
       Wrapped in a sync chain and executed via ONE sync_to_async call.
       This is slower but necessary for middleware that needs to wrap get_response.

    Performance impact:
    - Django built-in hooks: ~0.007ms (direct calls)
    - Third-party hooks: ~0.8ms (sync_to_async overhead)
    - With __call__-only: additional ~0.5ms per middleware

    Usage:
        api = BoltAPI(django_middleware=True)
    """

    __slots__ = (
        "middleware_classes",
        "get_response",
        "_django_hook_middleware",  # Django built-in: fast path (direct calls)
        "_thirdparty_hook_middleware",  # Third-party: safe path (sync_to_async)
        "_call_middleware_chain",  # __call__-only middleware chain (or None)
        "_call_middleware_chain_async",  # Precomputed sync_to_async wrapper
        "_request_phase_async",  # One thread hop for all request-phase hooks
        "_response_phase_async",  # One thread hop for all response-phase hooks
        "_conditional_response_checkers",  # Predicates for contrib response hooks that may block
        "_response_phase_conditional_async",  # Non-lane executor hop used only when a checker returns True
        "_hooks",  # The layer hooks of the stack, or None. See _pack_hooks.
        "_compatibility_chain",  # Correctness-first mixed hook/call-only path
        "_request_hooks",
        "_view_hooks",
        "_response_hooks",
        "_ordered_hook_middleware",  # Hook middleware in declared order
        "_needs_lane",
        "_csrf_phase_async",  # The request phase on a thread, when CsrfViewMiddleware can wait for a form
        "_allow_loop_reads_with_lane",
    )

    def __init__(self, middleware_classes: list):
        """
        Initialize the Django middleware stack.

        Args:
            middleware_classes: List of Django middleware classes (not instances)
                               in the order they should be applied (outermost first).
                               An entry can be the dotted path of a class.
        """
        if not DJANGO_AVAILABLE:
            raise ImportError(
                "Django is required to use DjangoMiddlewareStack. Install Django with: pip install django"
            )

        # A dotted path string becomes its class, as in DjangoMiddleware.
        middleware_classes = [
            import_string(middleware) if isinstance(middleware, str) else middleware
            for middleware in middleware_classes
        ]
        for middleware in middleware_classes:
            _check_capabilities(middleware)
        self.middleware_classes = middleware_classes
        self.get_response = None
        self._django_hook_middleware = []  # Django built-in: direct calls
        self._thirdparty_hook_middleware = []  # Third-party: sync_to_async
        self._call_middleware_chain = None  # __call__-only: sync chain
        self._call_middleware_chain_async = None
        self._request_phase_async = None
        self._response_phase_async = None
        self._conditional_response_checkers = ()
        self._response_phase_conditional_async = None
        self._hooks = None
        self._compatibility_chain = None
        self._ordered_hook_middleware = []
        self._request_hooks = self._view_hooks = self._response_hooks = ()
        lane_classes = [mw for mw in middleware_classes if _middleware_needs_lane(mw)]
        self._needs_lane = bool(lane_classes)
        self._csrf_phase_async = None
        self._allow_loop_reads_with_lane = bool(lane_classes) and all(
            _is_debug_toolbar_middleware(mw) for mw in lane_classes
        )

    def clone(self) -> DjangoMiddlewareStack:
        """Create an uninitialized copy for per-route chains."""
        return DjangoMiddlewareStack(list(self.middleware_classes))

    @property
    def supports_lane_dispatch(self) -> bool:
        """Whether a lane can run this stack with no event loop."""
        return not any(_needs_event_loop(middleware) for middleware in self.middleware_classes)

    @staticmethod
    def _has_hook_methods(middleware_class: type) -> bool:
        """Return True if middleware defines any Django hook methods.

        Such a middleware runs through its hooks. The stack does not call its
        ``__call__``, so ``process_view`` runs as with Django's ``MiddlewareMixin``.
        """
        return any(
            hasattr(middleware_class, method_name)
            for method_name in ("process_request", "process_view", "process_response")
        )

    def _create_hook_entry(self, middleware_class: type) -> dict[str, Any]:
        """Create a middleware hook entry with precomputed wrappers."""
        is_loop_safe = _is_loop_safe_hook_class(middleware_class)
        response_blocker = _contrib_response_blocker(middleware_class)
        instance = middleware_class(_noop_get_response)
        entry = {
            "instance": instance,
            "is_django_builtin": is_loop_safe,
            "response_may_block": response_blocker,
            "process_template_response": _template_hooks(instance),
        }
        for name in ("process_request", "process_view", "process_response", "process_exception"):
            raw = getattr(instance, name, None)
            # The plain sync hook. One thread hop runs all of them in order.
            entry[f"raw_{name}"] = raw
            # The compatibility chain calls hook by hook. A third-party hook can
            # block, so there it runs on a thread. Loop-safe contrib response hooks
            # keep a precomputed async wrapper used only when ``response_may_block`` is True.
            if name == "process_view" and _reads_form_on_loop(middleware_class):
                entry[name] = _csrf_view_hook(raw, thread_sensitive=self._needs_lane)
            elif raw is None or (is_loop_safe and (name != "process_response" or response_blocker is None)):
                entry[name] = raw
            else:
                entry[name] = sync_to_async(raw, thread_sensitive=self._needs_lane)
        return entry

    async def _invoke_hook(self, raw: Callable | None, hook: Callable | None, *args: Any) -> Any:
        """Call one hook of the compatibility chain. ``hook`` is ``raw`` or its thread hop."""
        if raw is None:
            return None
        if hook is raw or in_lane_mode():
            return raw(*args)
        return await hook(*args)

    def _create_middleware_instance(self, get_response: Callable) -> None:
        """
        Create middleware instances, separating into three categories:
        1. Django built-in & loop-safe contrib hook-based -> direct calls on WorkerLoop
        2. Third-party hook-based -> sync_to_async (safe for blocking I/O)
        3. __call__-only -> sync chain with sync_to_async (or async in compatibility chain)
        An async-only __call__ middleware or DebugToolbarMiddleware goes to the
        compatibility chain, which awaits it on WorkerLoop.
        """
        self.get_response = get_response
        self._django_hook_middleware = []
        self._thirdparty_hook_middleware = []
        self._call_middleware_chain = None
        self._call_middleware_chain_async = None
        self._request_phase_async = None
        self._csrf_phase_async = None
        self._response_phase_async = None
        self._conditional_response_checkers = ()
        self._response_phase_conditional_async = None
        self._hooks = None
        self._compatibility_chain = None
        self._ordered_hook_middleware = []

        call_only_classes = []

        for middleware_class in self.middleware_classes:
            if self._has_hook_methods(middleware_class):
                entry = self._create_hook_entry(middleware_class)
                self._ordered_hook_middleware.append(entry)

                if entry["is_django_builtin"]:
                    self._django_hook_middleware.append(entry["instance"])
                else:
                    self._thirdparty_hook_middleware.append(entry["instance"])
            else:
                call_only_classes.append(middleware_class)

        # A third-party hook can block, so it needs a thread hop. One hop
        # then runs all hooks of a phase, the Django built-in ones too.
        entries = self._ordered_hook_middleware
        # Keep the original positions for a response that ends the request phase early.
        self._request_hooks = tuple(
            (i, hook) for i, entry in enumerate(entries, 1) if (hook := entry["raw_process_request"]) is not None
        )
        self._view_hooks = tuple(hook for entry in entries if (hook := entry["raw_process_view"]) is not None)
        self._response_hooks = tuple(
            (i, hook) for i, entry in enumerate(entries, 1) if (hook := entry["raw_process_response"]) is not None
        )[::-1]
        if self._thirdparty_hook_middleware:
            if self._request_hooks or self._view_hooks:
                self._request_phase_async = sync_to_async(self._run_request_phase, thread_sensitive=self._needs_lane)
            if self._response_hooks:
                self._response_phase_async = sync_to_async(self._run_response_phase, thread_sensitive=self._needs_lane)
        else:
            if any(_reads_form_on_loop(type(entry["instance"])) for entry in entries):
                self._csrf_phase_async = sync_to_async(self._run_request_phase, thread_sensitive=self._needs_lane)
            checkers = tuple(
                e["response_may_block"]
                for e in entries
                if e["raw_process_response"] is not None and e["response_may_block"] is not None
            )
            if checkers:
                self._conditional_response_checkers = checkers
                self._response_phase_conditional_async = sync_to_async(
                    self._run_response_phase, thread_sensitive=self._needs_lane
                )

        # Django calls process_exception and process_template_response of the last middleware first.
        reversed_entries = self._ordered_hook_middleware[::-1]
        self._hooks = _pack_hooks(
            tuple(
                (entry["raw_process_exception"], entry["process_exception"])
                for entry in reversed_entries
                if entry["raw_process_exception"] is not None
            ),
            tuple(hook for entry in reversed_entries for hook in entry["process_template_response"]),
        )

        has_hook_middleware = bool(self._ordered_hook_middleware)
        has_call_only_middleware = bool(call_only_classes)

        # Compatibility fallback: mixed hook + __call__ middleware cannot be safely flattened
        # while preserving strict declared order and process_view semantics.
        # An async-only middleware or DebugToolbarMiddleware awaits on the event loop, so
        # the sync chain below cannot run it. The compatibility chain gives it an async get_response.
        if (has_hook_middleware and has_call_only_middleware) or any(
            _needs_event_loop(cls) or _is_debug_toolbar_middleware(cls) for cls in call_only_classes
        ):
            self._compatibility_chain = self._build_compatibility_chain()
            return

        # __call__-only stack: keep one sync_to_async boundary, precomputed at build time.
        if has_call_only_middleware:
            self._call_middleware_chain = self._build_call_only_chain(call_only_classes)
            self._call_middleware_chain_async = sync_to_async(
                self._call_middleware_chain, thread_sensitive=self._needs_lane
            )

    def _run_request_phase(self, django_request: HttpRequest, request: Request) -> tuple[HttpResponse | None, int]:
        """Run process_request and process_view of all hooks, in declared order.

        Return the short-circuit response, if one exists, and the count of
        middleware that the request entered.
        """
        for position, hook in self._request_hooks:
            response = hook(django_request)
            if response is not None:
                return response, position

        entered = len(self._ordered_hook_middleware)
        if self._request_hooks:
            _sync_request_attributes(django_request, request)
        if self._view_hooks and (view_func := _view_callback(request)) is not None:
            for hook in self._view_hooks:
                response = hook(django_request, view_func, _EMPTY_TUPLE, _EMPTY_DICT)
                if response is not None:
                    return _render_view_response(response), entered
            _sync_request_attributes(django_request, request)
        return None, entered

    def _run_response_phase(self, django_request: HttpRequest, django_response: HttpResponse, entered: int):
        """Run process_response of each entered middleware, in reverse order."""
        for position, hook in self._response_hooks:
            if position <= entered:
                django_response = hook(django_request, django_response)
        return django_response

    def _build_call_only_chain(self, call_only_classes: list) -> Callable:
        """Build the sync middleware chain for __call__-only middleware."""
        # The loop below fills these lists, the last middleware first.
        exception_hooks: list[tuple[Callable, Callable]] = []
        template_hooks: list[Callable] = []

        def innermost_sync_handler(django_request):
            """Sync bridge that calls async handler via async_to_sync."""
            ctx = _request_context.get()
            bolt_request = ctx["bolt_request"]

            _sync_request_attributes(django_request, bolt_request)
            try:
                if in_lane_mode():
                    bolt_resp = drive_on_lane(self.get_response(bolt_request))
                else:
                    bolt_resp = async_to_sync(self.get_response)(bolt_request)
            except Exception as exc:
                # This function runs on the thread of the request, so the hooks run direct.
                return _answer_exception_sync(bolt_request, exc)

            return _to_django_response(bolt_resp)

        chain = innermost_sync_handler
        for middleware_class in reversed(call_only_classes):
            chain = middleware_class(chain)
            exception_hooks.extend(_exception_hook_pairs(chain, middleware_class))
            template_hooks.extend(_template_hooks(chain))

        self._hooks = _pack_hooks(tuple(exception_hooks), tuple(template_hooks))
        return chain

    def _build_compatibility_chain(self) -> Callable:
        """Build correctness-first chain for mixed hook + __call__ middleware."""
        # The (raw hook, hook for the loop) pairs of process_exception. The loop
        # below fills these lists, the last middleware first.
        exception_hooks: list[tuple[Callable, Callable]] = []
        template_hooks: list[Callable] = []

        async def terminal(django_request):
            ctx = _request_context.get()
            bolt_request = ctx["bolt_request"]
            entered_hook_entries = ctx["entered_hook_entries"]

            _sync_request_attributes(django_request, bolt_request)

            view_func = _view_callback(bolt_request)
            ran_view_hook = False

            if view_func is not None:
                for entry in entered_hook_entries:
                    if entry["process_view"] is None:
                        continue
                    ran_view_hook = True
                    response = await self._invoke_hook(
                        entry["raw_process_view"],
                        entry["process_view"],
                        django_request,
                        view_func,
                        _EMPTY_TUPLE,
                        _EMPTY_DICT,
                    )
                    if response is not None:
                        return _render_view_response(response)
            if ran_view_hook:
                # process_view can set request attributes for the handler.
                _sync_request_attributes(django_request, bolt_request)

            try:
                bolt_response = await self.get_response(bolt_request)
            except Exception as exc:
                return await _answer_exception(bolt_request, exc)
            return _to_django_response(bolt_response)

        chain = terminal

        for middleware_class in reversed(self.middleware_classes):
            if self._has_hook_methods(middleware_class):
                entry = self._create_hook_entry(middleware_class)
                if entry["raw_process_exception"] is not None:
                    exception_hooks.append((entry["raw_process_exception"], entry["process_exception"]))
                template_hooks.extend(entry["process_template_response"])
                next_layer = chain

                async def hook_layer(django_request, *, _entry=entry, _next=next_layer):
                    ctx = _request_context.get()
                    entered_hook_entries = ctx["entered_hook_entries"]
                    entered_hook_entries.append(_entry)
                    try:
                        response = None
                        if _entry["process_request"] is not None:
                            response = await self._invoke_hook(
                                _entry["raw_process_request"],
                                _entry["process_request"],
                                django_request,
                            )
                        if response is None:
                            response = await _next(django_request)
                    finally:
                        entered_hook_entries.pop()

                    if _entry["process_response"] is not None:
                        blocker = _entry["response_may_block"]
                        if blocker is not None and not in_lane_mode() and not blocker(django_request, response):
                            response = _entry["raw_process_response"](django_request, response)
                        else:
                            response = await self._invoke_hook(
                                _entry["raw_process_response"],
                                _entry["process_response"],
                                django_request,
                                response,
                            )
                    return response

                chain = hook_layer
                continue

            next_layer = chain

            if _needs_event_loop(middleware_class):
                # Django gives an async-only middleware an async get_response.
                # The layer awaits its result, which can be any awaitable.
                instance = middleware_class(next_layer)
                exception_hooks.extend(
                    _exception_hook_pairs(instance, middleware_class, thread_sensitive=self._needs_lane)
                )
                template_hooks.extend(_template_hooks(instance))

                async def call_layer(django_request, *, _instance=instance):
                    return await _instance(django_request)

                chain = call_layer
                continue

            def get_response_sync(django_request, _next=next_layer):
                if in_lane_mode():
                    return drive_on_lane(_next(django_request))
                return async_to_sync(_next)(django_request)

            if _is_debug_toolbar_middleware(middleware_class):
                async_instance = middleware_class(next_layer)
                _install_djdt_hooks(async_instance)
                sync_instance = middleware_class(get_response_sync)
                exception_hooks.extend(
                    _exception_hook_pairs(async_instance, middleware_class, thread_sensitive=self._needs_lane)
                )
                template_hooks.extend(_template_hooks(async_instance))

                async def call_layer(django_request, *, _async_inst=async_instance, _sync_inst=sync_instance):
                    if in_lane_mode():
                        return _sync_inst(django_request)
                    return await _call_djdt(_async_inst, django_request)

                chain = call_layer
                continue

            instance = middleware_class(get_response_sync)
            exception_hooks.extend(_exception_hook_pairs(instance, middleware_class, thread_sensitive=self._needs_lane))
            template_hooks.extend(_template_hooks(instance))
            if iscoroutinefunction(instance):

                async def call_layer(django_request, *, _instance=instance):
                    return await _instance(django_request)

            else:
                call_layer_async = sync_to_async(instance, thread_sensitive=self._needs_lane)

                async def call_layer(django_request, *, _call_layer=call_layer_async):
                    if in_lane_mode():
                        return _call_layer.func(django_request)
                    return await _call_layer(django_request)

            chain = call_layer

        self._hooks = _pack_hooks(tuple(exception_hooks), tuple(template_hooks))
        return chain

    async def __call__(self, request: Request) -> Response:
        """Run the Django stack, using a request lane only when needed."""
        if not self._needs_lane:
            return await self._call(request)
        return await _run_request_affine(self._call, request, allow_loop_reads=self._allow_loop_reads_with_lane)

    async def _call(self, request: Request) -> Response:
        """
        Process request through the Django middleware stack.

        1. Convert the Bolt request to a Django request one time.
        2. Select the path:
           a. Hook and ``__call__`` middleware together: the compatibility chain.
           b. Hook middleware only: the request phase, the handler, the response phase.
              A phase with a third-party hook runs on the thread of the request.
           c. ``__call__`` middleware only: one sync chain on the thread of the request.
              A stack with an async-only middleware uses the compatibility chain (a).
        3. Convert the Django response to a Bolt response one time.
        """
        # 1. Single Bolt→Django conversion
        django_request = _convert_request(request)

        # An inner Django middleware and the render of a TemplateResponse call
        # process_exception and process_template_response of this stack, as Django does.
        hooks = self._hooks
        if hooks is not None:
            hooks_token = DJANGO_HOOKS.set((hooks, django_request, DJANGO_HOOKS.get()))
        try:
            # Mixed hook + call-only path: strict-order compatibility mode.
            if self._compatibility_chain is not None:
                ctx = {
                    "bolt_request": request,
                    "django_request": django_request,
                    "entered_hook_entries": [],
                }
                token = _request_context.set(ctx)
                try:
                    django_response = await self._compatibility_chain(django_request)
                finally:
                    _request_context.reset(token)
                return _to_bolt_response(django_response)

            # Hook-only path. A phase with a third-party hook uses one thread hop,
            # because that hook can block. All other phases run direct.
            if self._ordered_hook_middleware:
                inline = in_lane_mode()
                request_phase_async = self._request_phase_async
                if request_phase_async is None and self._csrf_phase_async is not None and request._streams_body:
                    request_phase_async = self._csrf_phase_async
                if inline or request_phase_async is None:
                    django_response, entered = self._run_request_phase(django_request, request)
                else:
                    django_response, entered = await request_phase_async(django_request, request)
                if django_response is None:
                    try:
                        bolt_response = await self.get_response(request)
                    except Exception as exc:
                        # process_response below gets the response for the exception.
                        if inline:
                            django_response = _answer_exception_sync(request, exc)
                        else:
                            django_response = await _answer_exception(request, exc)
                    else:
                        # No Django hook reads this response. Keep special bodies, cookies and
                        # custom headers on the normal conversion path.
                        if (
                            not self._response_hooks
                            and type(bolt_response) is MiddlewareResponse
                            and bolt_response.status_code == 200
                            and bolt_response._response_type == "json"
                            and type(bolt_response.body) is bytes
                            and bolt_response._body_kind == _BODY_BYTES
                            and not bolt_response._raw_cookies
                            and len(bolt_response.headers) == 1
                            and bolt_response.headers.get("content-type") == "application/json"
                        ):
                            return bolt_response
                        django_response = _to_django_response(bolt_response)
                if inline:
                    django_response = self._run_response_phase(django_request, django_response, entered)
                elif self._response_phase_async is not None:
                    django_response = await self._response_phase_async(django_request, django_response, entered)
                elif self._conditional_response_checkers and any(
                    check(django_request, django_response) for check in self._conditional_response_checkers
                ):
                    django_response = await self._response_phase_conditional_async(
                        django_request, django_response, entered
                    )
                else:
                    django_response = self._run_response_phase(django_request, django_response, entered)
                return _to_bolt_response(django_response)

            # __call__-only path (no hook middleware).
            if self._call_middleware_chain_async is not None:
                ctx = {
                    "bolt_request": request,
                    "django_request": django_request,
                }
                token = _request_context.set(ctx)
                try:
                    if in_lane_mode():
                        django_response = self._call_middleware_chain(django_request)
                    else:
                        django_response = await self._call_middleware_chain_async(django_request)
                finally:
                    _request_context.reset(token)
                return _to_bolt_response(django_response)

            # No middleware classes configured in the stack.
            return await self.get_response(request)
        finally:
            if hooks is not None:
                DJANGO_HOOKS.reset(hooks_token)

    def __repr__(self) -> str:
        names = [cls.__name__ for cls in self.middleware_classes]
        return f"DjangoMiddlewareStack([{', '.join(names)}])"


# ============================================================================
# Module-level helper functions (shared by DjangoMiddleware and DjangoMiddlewareStack)
# ============================================================================


def _to_django_request(request: Request) -> HttpRequest:
    """Convert Bolt Request to Django HttpRequest.

    Performance optimizations:
    - Reuse empty dicts/QueryDicts where possible
    - Use direct attribute assignment (faster than setattr)
    """
    streams_body = request._streams_body
    django_request = _StreamedBodyHttpRequest(request) if streams_body else _BoltHttpRequest(request.state)

    # Copy basic attributes (direct assignment is faster)
    django_request.method = request.method
    # Django servers give the decoded path. Rust gives the encoded one.
    path = request.path
    if "%" in path:
        # An invalid UTF-8 sequence stays percent-encoded, as in Django's WSGI handler.
        path = repercent_broken_unicode(unquote_to_bytes(path)).decode()
        request.META["PATH_INFO"] = path
    django_request.path = path
    django_request.path_info = path

    # One META dict per request. Rust builds it once (REMOTE_ADDR from the
    # client-ip resolver, SERVER_NAME from Host, HTTP_* headers) and caches it,
    # so middleware writes (CSRF_COOKIE) are visible to the handler's request.META.
    django_request.META = request.META

    # Django reads cookies as strings. A typed Cookie() parameter holds its
    # converted value in request.cookies, so use the strings as they arrived.
    # Note: When django_middleware is enabled, needs_cookies=True is set at registration
    # time, ensuring Rust always parses and passes cookies to Python
    django_request.COOKIES = request.raw_cookies

    # Query params. Django parses the encoded query string, so a repeated key
    # keeps all its values. Rust gives one value for a key that the handler does not declare as a list.
    query_string = django_request.META["QUERY_STRING"]
    if query_string:
        django_request.GET = QueryDict(query_string, mutable=True)
    else:
        django_request.GET = _get_empty_querydict()  # Reuse singleton (no allocation)

    # Store body for raw access
    if not streams_body:
        body = request.body or b""
        django_request._body = body
        # An empty body needs a stream too, so request.read() gives b"" as in Django.
        django_request._stream = io.BytesIO(body)

    # Django parses POST and FILES on first read, from the content type.
    # This gives a multipart form to CsrfViewMiddleware, as with Django.
    django_request._set_content_type_params(django_request.META)

    return django_request


def _to_django_request_with_script_name(request: Request) -> HttpRequest:
    """Convert a request of a server with ``FORCE_SCRIPT_NAME``, as Django's ``WSGIRequest`` does.

    ``request.path`` has the script name, so the Django ``path`` has it too.
    The Django ``path_info`` has no script name.
    """
    django_request = _to_django_request(request)
    path_info = request.path_info
    if "%" in path_info:
        # The script name has no "%" (see _script_prefix.configure), so the
        # decoded path is the script name, then the decoded path info.
        path_info = repercent_broken_unicode(unquote_to_bytes(path_info)).decode()
        request.META["PATH_INFO"] = path_info
    django_request.path_info = path_info
    return django_request


def use_script_name() -> None:
    """Convert each request from now on with the paths of ``FORCE_SCRIPT_NAME``.

    ``_script_prefix.configure()`` calls this when the first server or client
    with the setting starts. Without the setting, a request has the same path
    and path info, so the conversion stays as it was.
    """
    global _convert_request
    _convert_request = _to_django_request_with_script_name


# The conversion of each Django middleware request. See use_script_name().
_convert_request = _to_django_request


def _should_adopt_django_user(django_user: Any, bolt_request: Request) -> bool:
    """
    Decide whether a user set on the Django request should replace
    bolt_request.user.

    Bolt route-level auth (JWT/API key, validated in Rust) attaches a lazy
    user in _dispatch BEFORE the Django middleware chain runs. Django's
    AuthenticationMiddleware then unconditionally sets its own session-based
    user — AnonymousUser for requests authenticated only via Bolt auth —
    which must not clobber the Bolt user (the backend's get_user would then
    never run).

    Rules:
    - No Bolt user set, or a user set to None → adopt Django's user (plain
      Django behavior). The check of an unset user does not read
      ``bolt_request.user``, which makes an anonymous user.
    - Django user is already the request user → adopt it again. Each
      ``DjangoMiddleware`` wrapper copies the attributes, and a later copy
      must keep Django's ``auser`` for a user that an earlier copy adopted.
    - Django user is AuthenticationMiddleware's still-unevaluated lazy
      default → keep the Bolt user (also avoids forcing a session query).
    - Django user was evaluated or explicitly assigned (login(),
      impersonation middleware) → adopt it only if it is actually
      authenticated; an anonymous result never overrides Bolt auth.
    """
    if not bolt_request._has_user:
        return True
    bolt_user = bolt_request.user
    if bolt_user is None or bolt_user is django_user:
        return True
    if isinstance(django_user, LazyObject) and django_user._wrapped is empty:
        return False
    return bool(getattr(django_user, "is_authenticated", False))


def _route_sync_force(user: Any) -> None:
    """Make a sync read of Django's lazy session user run through ``run_orm_blocking``.

    ``AuthenticationMiddleware`` sets a ``SimpleLazyObject`` whose setup runs
    the session query on the thread that reads it. On the event loop, Django's
    guard raises ``SynchronousOnlyOperation``. ``run_orm_blocking`` runs the
    query on the lane of the request, or inline with the guard satisfied.
    Each wrapper copies the user again, so a routed setup stays as it is.
    """
    if not isinstance(user, LazyObject):
        return
    state = user.__dict__
    if state["_wrapped"] is not empty:
        return
    setupfunc = state["_setupfunc"]
    if type(setupfunc) is partial and setupfunc.func is run_orm_blocking:
        return
    # LazyObject.__setattr__ forwards names other than _wrapped to the user, which forces it.
    state["_setupfunc"] = partial(run_orm_blocking, setupfunc)


def _sync_request_attributes(django_request: HttpRequest, bolt_request: Request) -> None:
    """
    Sync attributes added by Django middleware to Bolt request.

    Django middlewares commonly add:
    - request.user (AuthenticationMiddleware) - SimpleLazyObject for sync access
    - request.auser (AuthenticationMiddleware) - async callable for async access
    - request.session (SessionMiddleware)
    - request.csrf_processing_done (CsrfViewMiddleware)

    Custom middleware can add arbitrary attributes which are synced to request.state
    since PyRequest is a Rust object with fixed attributes.

    Performance: Uses getattr(obj, attr, None) pattern instead of hasattr() + access
    to avoid double attribute lookup.
    """
    # Sync user (SimpleLazyObject) for sync access - this is a writable attribute on PyRequest
    user = getattr(django_request, "user", None)
    auser = getattr(django_request, "auser", None)
    if user is not None:
        if _should_adopt_django_user(user, bolt_request):
            _route_sync_force(user)
            bolt_request.user = user
            # Sync auser (async callable) for async access via `await request.auser()`
            if auser is not None:
                bolt_request.state["auser"] = auser
        else:
            # Keep the Bolt-auth user. Without a state entry, request.auser
            # falls back to the async loader of that user (LazyUser.aload),
            # not to Django's session-based (anonymous) auser.
            bolt_request.state.pop("auser", None)
    elif auser is not None:
        bolt_request.state["auser"] = auser

    # Sync session to state
    session = getattr(django_request, "session", None)
    if session is not None:
        bolt_request.state["session"] = session

    # Sync _messages for Django's messages framework
    # This enables {% for message in messages %} in templates when using MessageMiddleware
    messages = getattr(django_request, "_messages", None)
    if messages is not None:
        bolt_request.state["_messages"] = messages

    # Sync other common middleware attributes to state (use getattr pattern)
    csrf_processing_done = getattr(django_request, "csrf_processing_done", None)
    if csrf_processing_done is not None:
        bolt_request.state["csrf_processing_done"] = csrf_processing_done

    csrf_cookie_needs_reset = getattr(django_request, "csrf_cookie_needs_reset", None)
    if csrf_cookie_needs_reset is not None:
        bolt_request.state["csrf_cookie_needs_reset"] = csrf_cookie_needs_reset

    # Copy custom middleware attributes, such as the ``tenant`` of
    # django-tenants. An async handler can then read them on any thread.
    for name, value in django_request.__dict__.items():
        if name not in _STANDARD_REQUEST_ATTRS and name[0] != "_":
            bolt_request.state[name] = value


def _extract_preserved_body(response: Any) -> tuple[int, Any] | None:
    """Return special file/stream body payloads that must survive middleware hops."""
    body_kind = getattr(response, "_body_kind", None)
    if body_kind not in _PRESERVED_BODY_KINDS or not hasattr(response, "body"):
        return None
    return body_kind, response.body


def _store_preserved_body(django_response: HttpResponse, preserved_body: tuple[int, Any] | None) -> None:
    """Attach preserved transport metadata to a Django response when needed."""
    if preserved_body is None:
        return

    body_kind, body = preserved_body
    setattr(django_response, _PRESERVED_BODY_ATTR, body)
    setattr(django_response, _PRESERVED_BODY_KIND_ATTR, body_kind)


def _load_preserved_body(django_response: HttpResponse) -> tuple[int, Any] | None:
    """Load preserved transport metadata from a Django response if present."""
    body_kind = getattr(django_response, _PRESERVED_BODY_KIND_ATTR, None)
    if body_kind not in _PRESERVED_BODY_KINDS:
        return None

    body = getattr(django_response, _PRESERVED_BODY_ATTR, None)
    if body is None:
        return None

    return body_kind, body


def _to_django_response(response: Response) -> HttpResponse:
    """Convert Bolt Response/MiddlewareResponse to Django HttpResponse.

    Also handles Django HttpResponse pass-through (from decorators like @login_required).
    A Bolt response object, such as HTML or Redirect, becomes a MiddlewareResponse first.
    """
    # Fast path: if already a Django HttpResponse, return as-is
    if isinstance(response, HttpResponse):
        return response

    if response.__class__ is not MiddlewareResponse and isinstance(response, _BOLT_RESPONSE_TYPES):
        response = MiddlewareResponse.from_tuple(serialize_bolt_response(response))

    # Handle different response types
    preserved_body = _extract_preserved_body(response)

    if hasattr(response, "body"):
        # MiddlewareResponse has .body
        if preserved_body is not None:
            # Preserve file/stream payloads across Django middleware instead of
            # coercing them into plain response bytes (which turns file bodies
            # into raw filesystem paths and drops streaming semantics).
            content = b""
        else:
            body = response.body
            # A middleware can set a bytearray or a memoryview. str() of it is its repr.
            content = bytes(body) if isinstance(body, (bytes, bytearray, memoryview)) else str(body).encode()
    elif hasattr(response, "content"):
        content = response.content if isinstance(response.content, bytes) else str(response.content).encode()
    else:
        content = b""

    status_code = getattr(response, "status_code", 200)
    headers = getattr(response, "headers", {})
    content_type, remaining_headers = _split_content_type_headers(headers)
    if content_type is None and not isinstance(response, MiddlewareResponse):
        # A MiddlewareResponse holds its Content-Type in its headers. Other
        # objects get the one of their response type.
        content_type = _response_type_content_type(getattr(response, "_response_type", "json"))

    django_response = HttpResponse(content=content, status=status_code, content_type=content_type or None)
    if not content_type:
        # HttpResponse always sets a Content-Type. Bolt sends none for this type.
        del django_response["Content-Type"]

    if remaining_headers:
        for key, value in remaining_headers:
            django_response[key] = value

    # Keep ordinary Django morsels for middleware that reads or changes cookies.
    raw_cookies = getattr(response, "_raw_cookies", None)
    if raw_cookies:
        populate_response_cookies(django_response.cookies, raw_cookies)

    _store_preserved_body(django_response, preserved_body)
    return django_response


async def _stream_django_response(django_response: HttpResponse):
    """Yield the chunks of a Django streaming response, then close it."""
    try:
        if django_response.is_async:
            async for chunk in django_response.streaming_content:
                yield chunk
        else:
            for chunk in django_response.streaming_content:
                yield chunk
    finally:
        django_response.close()


def _to_bolt_response(django_response: HttpResponse) -> MiddlewareResponse:
    """Convert Django HttpResponse to MiddlewareResponse for chain compatibility."""
    headers = dict(django_response.items())
    preserved_body = _load_preserved_body(django_response)

    # Django's set_cookie() stores cookies apart from the headers. Rust serializes them.
    # CsrfViewMiddleware.process_response sets the CSRF cookie this way.
    raw_cookies = django_cookie_tuples(django_response)

    # A Django streaming response, such as FileResponse, has no ``content``.
    streaming = django_response.streaming
    body = StreamingResponse(_stream_django_response(django_response)) if streaming else django_response.content
    # The headers hold the Content-Type. A response without one stays without one.
    response_type = "json" if django_response.has_header("Content-Type") else "empty"
    body_kind = _BODY_BYTES

    if preserved_body is not None:
        body_kind, body = preserved_body
    elif streaming:
        body_kind = _BODY_STREAM
    if body_kind != _BODY_BYTES:
        response_type = "file" if body_kind == _BODY_FILE else "streaming"
        # The final Rust file/stream response computes its own transport length.
        headers = {k: v for k, v in headers.items() if k.lower() not in _REBUILT_BODY_HEADER_NAMES}

    return MiddlewareResponse(
        status_code=django_response.status_code,
        headers=headers,
        body=body,
        response_type=response_type,
        raw_cookies=raw_cookies,
        body_kind=body_kind,
    )


__all__ = ["DjangoMiddleware", "DjangoMiddlewareStack"]
