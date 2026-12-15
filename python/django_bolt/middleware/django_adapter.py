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
import logging
import threading
from asyncio.events import _get_running_loop
from collections.abc import Callable
from functools import partial
from http.cookies import SimpleCookie
from inspect import isawaitable, unwrap
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_to_bytes

import msgspec

from .. import async_orm
from .._core import RequestLane, populate_response_cookies
from .._template_response import DJANGO_HOOKS, HOOK_ERROR_ATTR, render_template_response
from ..analysis import _never_suspends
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
    from django.http import HttpRequest, HttpResponse, QueryDict, StreamingHttpResponse
    from django.http.cookie import parse_cookie
    from django.http.multipartparser import MultiPartParserError
    from django.template.response import SimpleTemplateResponse
    from django.utils.deprecation import MiddlewareMixin
    from django.utils.encoding import repercent_broken_unicode
    from django.utils.functional import LazyObject, empty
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

    DJANGO_AVAILABLE = True
except ImportError:
    DJANGO_AVAILABLE = False
    django_settings = None
    connections = None
    _BoltHttpRequest = None
    async_to_sync = None
    ThreadSensitiveContext = None
    SyncToAsync = None
    HttpRequest = None
    repercent_broken_unicode = None
    HttpResponse = None
    StreamingHttpResponse = None
    parse_cookie = None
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

logger = logging.getLogger(__name__)

# One hook middleware instance per configured position, also when two chains
# of one stack are built at the same time.
_HOOK_INSTANCE_LOCK = threading.Lock()

_PRESERVED_BODY_ATTR = "_bolt_preserved_body"
_PRESERVED_BODY_KIND_ATTR = "_bolt_preserved_body_kind"
# Django's SimpleCookie keys cookies by name, but a Bolt response can set two
# cookies with one name and different Path or Domain. The raw list is kept on
# the Django response, with the populated morsels and the raw cookie that each
# one ended at, so only a real middleware change is reconciled.
_PRESERVED_COOKIES_ATTR = "_bolt_preserved_cookies"
_PRESERVED_COOKIES_STATE_ATTR = "_bolt_preserved_cookies_state"
_PRESERVED_COOKIES_JAR_ATTR = "_bolt_preserved_cookies_jar"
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
                    response = view_hook(django_request, callback, _EMPTY_TUPLE, _view_kwargs(bolt_request))
                else:
                    response = await view_hook(django_request, callback, _EMPTY_TUPLE, _view_kwargs(bolt_request))
                if response is not None:
                    return _render_view_response(response)
                # process_view can set request attributes for the handler.
                _sync_request_attributes(django_request, bolt_request)

            # Await the async get_response directly - no bridging needed
            try:
                bolt_resp = await self.get_response(bolt_request)
            except Exception as exc:
                return await _answer_exception(bolt_request, exc)
            django_response = _to_django_response(bolt_resp)
            _align_csrf_cookie(django_request, django_response)
            return django_response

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
        if raw_view_hook is not None and not _is_loop_safe_hook_class(self.middleware_class):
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
                    response = lane_view_hook(django_request, callback, _EMPTY_TUPLE, _view_kwargs(bolt_request))
                    if response is not None:
                        return _render_view_response(response)
                    # process_view can set request attributes for the handler.
                    _sync_request_attributes(django_request, bolt_request)
                try:
                    bolt_resp = drive_on_lane(self.get_response(bolt_request))
                except Exception as exc:
                    return _answer_exception_sync(bolt_request, exc)
                django_response = _to_django_response(bolt_resp)
                _align_csrf_cookie(django_request, django_response)
                return django_response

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
                    response = _render_view_response(response)
                    # A later process_response can replace this response, so
                    # the helper must keep the stream until it is final.
                    _track_helper_django_stream(response)
                    return response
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
                    response = _render_view_response(response)
                    # A later process_response can replace this response, so
                    # the helper must keep the stream until it is final.
                    _track_helper_django_stream(response)
                    return response
    # An async formatter that can suspend is awaited here. On a lane, its sync call waits.
    meta = _route_meta(request)
    on_loop = meta["_chain_error_response_on_loop"] if meta is not None else None
    if on_loop is None or in_lane_mode():
        return _to_django_response(_error_response(request, exception))
    return _to_django_response(await on_loop(exception, request))


def _error_response(request: Request, exception: Exception) -> MiddlewareResponse:
    """Return the error response of the API for an exception of the handler.

    Django makes the error response at the innermost point of the chain. Thus
    ``process_response`` of each middleware gets it, for example to save the
    session or to add a header. This call does not suspend, so it stays on a lane.
    """
    meta = _route_meta(request)
    if meta is None:
        raise exception
    return meta["_chain_error_response"](exception, request)


# The metadata that the current helper chain runs with. It is a ContextVar,
# because overlapping helper calls on one request share request.state.
_VIEW_META: contextvars.ContextVar[dict | None] = contextvars.ContextVar("bolt_view_meta", default=None)
# Middleware attributes written by a nested helper belong to that invocation,
# not to the enclosing route's shared PyRequest.state dictionary.
_HELPER_STATE: contextvars.ContextVar[dict | None] = contextvars.ContextVar("bolt_helper_state", default=None)

# The Django request that the innermost middleware chain passes to the helper
# view. Middleware can copy the request, and the view must get that copy.
_HELPER_DJANGO_REQUEST: contextvars.ContextVar[Any] = contextvars.ContextVar("bolt_helper_django_request", default=None)
_HELPER_DJANGO_STREAM_OWNERS: contextvars.ContextVar[list[StreamingHttpResponse] | None] = contextvars.ContextVar(
    "bolt_helper_django_stream_owners", default=None
)


def _track_helper_django_stream(response: Any) -> None:
    """Retain a Django stream returned by a helper middleware layer."""
    owners = _HELPER_DJANGO_STREAM_OWNERS.get()
    if owners is None or not isinstance(response, StreamingHttpResponse):
        return
    if not any(existing is response for existing in owners):
        owners.append(response)


def _route_meta(request: Request) -> dict | None:
    """Return the metadata of the view that the current chain runs."""
    meta = _VIEW_META.get()
    return request.state.get("_route_meta") if meta is None else meta


def _is_async_callable(func: Any) -> bool:
    """Whether calling ``func`` itself is an async operation."""
    if iscoroutinefunction(func):
        return True
    return callable(func) and iscoroutinefunction(type(func).__call__)


def _is_async_callable_for_lane(func: Any) -> bool:
    """Whether ``func`` is async, including a sync decorator around an async view."""
    if _is_async_callable(func):
        return True
    unwrapped = unwrap(func)
    return unwrapped is not func and _is_async_callable_for_lane(unwrapped)


def _async_callable_may_suspend(func: Any) -> bool:
    """Whether ``func`` can suspend while it is driven inline on a request lane.

    A sync decorator around an async view is classified by the view that it
    wraps. An async call is classified by its own code, or by the ``__call__``
    of a callable instance.
    """
    if _is_async_callable(func):
        target = func
        if getattr(target, "__code__", None) is None:
            target = type(func).__call__
        # An async callable with no Python code, such as a C wrapper or a
        # partial, is not known to finish in one step.
        return not _never_suspends(target)
    unwrapped = unwrap(func)
    return unwrapped is not func and _async_callable_may_suspend(unwrapped)


def _await_helper_result_on_bridge(awaitable: Any) -> Any:
    """Resolve a sync callable's awaitable result on the bridged event loop."""

    async def resolve():
        return await awaitable

    return async_to_sync(resolve)()


def _ensure_sync_view_lane_compatible(view: Any) -> None:
    """Reject sync helper views on a lane: asyncio.run would lose lane affinity and ORM safety."""
    if in_lane_mode() and not _is_async_callable_for_lane(view):
        raise RuntimeError(
            "run_view_with_middleware() cannot run a synchronous view on a request lane; "
            "use an async view, or bridge the helper from synchronous code with async_to_sync()"
        )


def _view_kwargs(request: Request) -> dict:
    """Return the keyword arguments that process_view gets for the view.

    An empty dictionary of the helper stays that dictionary, so a keyword that
    middleware adds reaches the view.
    """
    meta = _route_meta(request)
    if meta is None:
        return _EMPTY_DICT
    view_kwargs = meta.get("view_kwargs")
    return _EMPTY_DICT if view_kwargs is None else view_kwargs


def _view_callback(request: Request) -> Callable | None:
    """Return the view that ``process_view`` gets: the route handler, as Django gives the view.

    A request that Rust answers has no view (None), because no view runs for it.
    Thus no ``process_view`` runs, and ``CsrfViewMiddleware`` does not read its empty body.

    Django middleware reads the flags of view decorators on it, for example
    ``csrf_exempt`` (CsrfViewMiddleware) and ``login_required`` (LoginRequiredMiddleware).
    """
    meta = _route_meta(request)
    if meta is None or (meta["_takes_rust_answer"] and request._rust_answer is not None):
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
        "_hook_instances",  # Hook middleware instance by configured position, shared by the chains
        "_needs_lane",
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
        # A hook middleware instance is stateless across requests, as in Django,
        # so every chain of this stack reuses it. The position is the key: a
        # class that is configured twice has two independent instances, as in
        # Django. Only __call__-only middleware needs an instance per chain,
        # because it holds get_response.
        self._hook_instances: dict[int, Any] = {}
        self._request_hooks = self._view_hooks = self._response_hooks = ()
        lane_classes = [mw for mw in middleware_classes if _middleware_needs_lane(mw)]
        self._needs_lane = bool(lane_classes)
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

    def _create_hook_entry(self, middleware_class: type, position: int) -> dict[str, Any]:
        """Create a middleware hook entry with precomputed wrappers.

        ``position`` is the index in the configured stack. It keys the shared
        instance, so two entries of one class are two instances, and each
        position keeps its instance across the chains of the stack.
        """
        is_loop_safe = _is_loop_safe_hook_class(middleware_class)
        response_blocker = _contrib_response_blocker(middleware_class)
        # The registry is shared by the chains of the stack, which can run on
        # several threads at once. One instance per position is created once.
        with _HOOK_INSTANCE_LOCK:
            instance = self._hook_instances.get(position)
            if instance is None:
                instance = middleware_class(_noop_get_response)
                self._hook_instances[position] = instance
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
            if raw is None or (is_loop_safe and (name != "process_response" or response_blocker is None)):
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
        self._response_phase_async = None
        self._conditional_response_checkers = ()
        self._response_phase_conditional_async = None
        self._hooks = None
        self._compatibility_chain = None
        self._ordered_hook_middleware = []

        call_only_classes = []

        for position, middleware_class in enumerate(self.middleware_classes):
            if self._has_hook_methods(middleware_class):
                entry = self._create_hook_entry(middleware_class, position)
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
                _track_helper_django_stream(response)
                return response, position

        entered = len(self._ordered_hook_middleware)
        if self._request_hooks:
            _sync_request_attributes(django_request, request)
        if self._view_hooks and (view_func := _view_callback(request)) is not None:
            for hook in self._view_hooks:
                response = hook(django_request, view_func, _EMPTY_TUPLE, _view_kwargs(request))
                if response is not None:
                    response = _render_view_response(response)
                    _track_helper_django_stream(response)
                    return response, entered
            _sync_request_attributes(django_request, request)
        return None, entered

    def _run_response_phase(self, django_request: HttpRequest, django_response: HttpResponse, entered: int):
        """Run process_response of each entered middleware, in reverse order."""
        _align_csrf_cookie(django_request, django_response)
        for position, hook in self._response_hooks:
            if position <= entered:
                django_response = hook(django_request, django_response)
                _track_helper_django_stream(django_response)
                _align_csrf_cookie(django_request, django_response)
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
            request_token = _HELPER_DJANGO_REQUEST.set(django_request)
            hooks_layer = DJANGO_HOOKS.get()
            hooks_token = (
                DJANGO_HOOKS.set((hooks_layer[0], django_request, hooks_layer[2]))
                if hooks_layer is not None and hooks_layer[0] is self._hooks
                else None
            )
            try:
                if in_lane_mode():
                    bolt_resp = drive_on_lane(self.get_response(bolt_request))
                else:
                    bolt_resp = async_to_sync(self.get_response)(bolt_request)
            except Exception as exc:
                # This function runs on the thread of the request, so the hooks run direct.
                return _answer_exception_sync(bolt_request, exc)
            finally:
                if hooks_token is not None:
                    DJANGO_HOOKS.reset(hooks_token)
                _HELPER_DJANGO_REQUEST.reset(request_token)

            django_response = _to_django_response(bolt_resp)
            _align_csrf_cookie(django_request, django_response)
            return django_response

        chain = innermost_sync_handler
        for middleware_class in reversed(call_only_classes):
            instance = middleware_class(chain)
            exception_hooks.extend(_exception_hook_pairs(instance, middleware_class))
            template_hooks.extend(_template_hooks(instance))

            def tracking_layer(django_request, *, _instance=instance):
                response = _instance(django_request)
                _track_helper_django_stream(response)
                return response

            chain = tracking_layer

        self._hooks = _pack_hooks(tuple(exception_hooks), tuple(template_hooks))
        return chain

    def _build_compatibility_chain(self) -> Callable:
        """Build correctness-first chain for mixed hook + __call__ middleware."""
        # The (raw hook, hook for the loop) pairs of process_exception. The loop
        # below fills these lists, the last middleware first.
        exception_hooks: list[tuple[Callable, Callable]] = []
        template_hooks: list[Callable] = []

        async def terminal(django_request):
            # Bind the actual request passed by call-only middleware before
            # process_view. A process_view short-circuit can return a
            # TemplateResponse, whose template hooks must see this same copy.
            request_token = _HELPER_DJANGO_REQUEST.set(django_request)
            hooks_layer = DJANGO_HOOKS.get()
            hooks_token = (
                DJANGO_HOOKS.set((hooks_layer[0], django_request, hooks_layer[2]))
                if hooks_layer is not None and hooks_layer[0] is self._hooks
                else None
            )
            try:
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
                            _view_kwargs(bolt_request),
                        )
                        if response is not None:
                            response = _render_view_response(response)
                            _track_helper_django_stream(response)
                            return response
                if ran_view_hook:
                    # process_view can set request attributes for the handler.
                    _sync_request_attributes(django_request, bolt_request)

                try:
                    bolt_response = await self.get_response(bolt_request)
                except Exception as exc:
                    return await _answer_exception(bolt_request, exc)
                return _to_django_response(bolt_response)
            finally:
                if hooks_token is not None:
                    DJANGO_HOOKS.reset(hooks_token)
                _HELPER_DJANGO_REQUEST.reset(request_token)

        chain = terminal

        for position in range(len(self.middleware_classes) - 1, -1, -1):
            middleware_class = self.middleware_classes[position]
            if self._has_hook_methods(middleware_class):
                entry = self._create_hook_entry(middleware_class, position)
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
                            if response is not None:
                                # process_response can replace this response,
                                # so keep a stream of it before that runs.
                                _track_helper_django_stream(response)
                        if response is None:
                            response = await _next(django_request)
                    finally:
                        entered_hook_entries.pop()

                    if _entry["process_response"] is not None:
                        _align_csrf_cookie(django_request, response)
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
                    _track_helper_django_stream(response)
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
                    response = await _instance(django_request)
                    _track_helper_django_stream(response)
                    return response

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
                        response = _sync_inst(django_request)
                    else:
                        response = await _call_djdt(_async_inst, django_request)
                    _track_helper_django_stream(response)
                    return response

                chain = call_layer
                continue

            instance = middleware_class(get_response_sync)
            exception_hooks.extend(_exception_hook_pairs(instance, middleware_class, thread_sensitive=self._needs_lane))
            template_hooks.extend(_template_hooks(instance))
            if iscoroutinefunction(instance):

                async def call_layer(django_request, *, _instance=instance):
                    response = await _instance(django_request)
                    _track_helper_django_stream(response)
                    return response

            else:
                call_layer_async = sync_to_async(instance, thread_sensitive=self._needs_lane)

                async def call_layer(django_request, *, _call_layer=call_layer_async):
                    if in_lane_mode():
                        response = _call_layer.func(django_request)
                    else:
                        response = await _call_layer(django_request)
                    _track_helper_django_stream(response)
                    return response

            chain = call_layer

        self._hooks = _pack_hooks(tuple(exception_hooks), tuple(template_hooks))
        return chain

    async def __call__(self, request: Request) -> Response:
        """Run the Django stack, using a request lane only when needed."""
        if not self._needs_lane:
            return await self._call(request)
        return await _run_request_affine(self._call, request, allow_loop_reads=self._allow_loop_reads_with_lane)

    async def _call(self, request: Request, django_request: HttpRequest | None = None) -> Response:
        """
        Process request through the Django middleware stack.

        1. Convert the Bolt request to a Django request one time, unless the
           caller already built it.
        2. Select the path:
           a. Hook and ``__call__`` middleware together: the compatibility chain.
           b. Hook middleware only: the request phase, the handler, the response phase.
              A phase with a third-party hook runs on the thread of the request.
           c. ``__call__`` middleware only: one sync chain on the thread of the request.
              A stack with an async-only middleware uses the compatibility chain (a).
        3. Convert the Django response to a Bolt response one time.
        """
        # 1. Single Bolt→Django conversion
        if django_request is None:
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
                if inline or self._request_phase_async is None:
                    django_response, entered = self._run_request_phase(django_request, request)
                else:
                    django_response, entered = await self._request_phase_async(django_request, request)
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
                    # A hook that may block (a database-backed session save)
                    # runs on this lane, with the loop hidden from Django's
                    # synchronous ORM guard.
                    if (
                        _get_running_loop() is not None
                        and self._conditional_response_checkers
                        and any(check(django_request, django_response) for check in self._conditional_response_checkers)
                    ):
                        django_response = run_orm_blocking(
                            self._run_response_phase, django_request, django_response, entered
                        )
                    else:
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

    async def run_with_view(
        self, request: Request, view: Callable[[HttpRequest], Any], view_kwargs: dict[str, Any] | None = None
    ) -> Any:
        """Run this stack around ``view(django_request, **view_kwargs)`` and return its response.

        The view gets the same ``HttpRequest`` that the middleware changed, so
        it sees the session, the user and the messages that middleware set. The
        error-page helper uses this to render a template in a normal Django flow.

        The stack is cloned, so this does not change the stack of the API while
        other requests use it.
        """
        _ensure_sync_view_lane_compatible(view)
        kwargs = {} if view_kwargs is None else view_kwargs
        # The request, CSP nonce binding and META writes all belong to this helper.
        # Copying the state preserves an inherited lazy nonce, while later writes
        # (including a fresh CSP nonce) stay local to this invocation.
        helper_state = dict(request.state)
        django_request = _convert_request(request, state=helper_state, meta=dict(request.META))
        initial_csrf_secret = django_request.META.get("CSRF_COOKIE")
        initial_csrf_needs = bool(django_request.META.get("CSRF_COOKIE_NEEDS_UPDATE"))
        owned_stream_bodies: list[Any] = []
        owned_django_streams: list[StreamingHttpResponse] = []
        # The Django request that the view actually got. A call-only middleware
        # can forward a copy with its own META, and the CSRF refresh must come
        # from that copy, not from the helper's original request.
        view_requests: list[HttpRequest] = []

        async def terminal(_bolt_request):
            # A call-only middleware can pass a copy of the request to
            # get_response. The innermost chain records it for the view.
            view_request = _HELPER_DJANGO_REQUEST.get()
            if view_request is None:
                view_request = django_request
            view_requests.append(view_request)
            if _is_async_callable(view):
                result = view(view_request, **kwargs)
            elif in_lane_mode():
                # A synchronous decorator around an async view can do sync ORM
                # work before it returns its coroutine. Temporarily clear the
                # active loop for that wrapper, but keep the call on this lane.
                if (
                    _get_running_loop() is not None
                    and _is_async_callable_for_lane(view)
                    and not _is_async_callable(view)
                ):
                    result = run_orm_blocking(partial(view, view_request, **kwargs))
                else:
                    # The lane owns this thread and its thread-local state. A
                    # thread hop would leave that state behind.
                    result = view(view_request, **kwargs)
            else:
                # A sync view can block or read the ORM. Run it where Django
                # allows that, as the __call__ of a middleware runs.
                result = await sync_to_async(view, thread_sensitive=True)(view_request, **kwargs)
            if isawaitable(result):
                # This terminal is already running on an event loop. On a lane,
                # bridge only when no loop is active on this thread.
                result = (
                    _await_helper_result_on_bridge(result)
                    if in_lane_mode() and _get_running_loop() is None
                    else await result
                )
            if isinstance(result, SimpleTemplateResponse):
                # Run process_template_response of the stack, then render. The
                # render can query the database, so it runs where the ORM can.
                result = run_orm_blocking(render_template_response, result)
            django_response = _to_django_response(result)
            if isinstance(django_response, StreamingHttpResponse):
                # FileResponse and other Django streams pass through unchanged.
                # A middleware can replace them, so retain ownership until the
                # complete helper chain has selected its final response.
                owned_django_streams.append(django_response)
            else:
                preserved_body = _load_preserved_body(django_response)
                if preserved_body is not None and preserved_body[0] != _BODY_BYTES:
                    # A middleware can replace this response and thereby lose the
                    # only reference to its iterator. Keep ownership until the
                    # complete helper chain has selected its final response.
                    owned_stream_bodies.append(preserved_body[1])
                stream_source = getattr(django_response, "_bolt_stream_source", None)
                if stream_source is not None and not any(
                    existing is stream_source for existing in owned_django_streams
                ):
                    # The buffered body hides the stream. Keep the source owned
                    # so a replacement or rejection closes it.
                    owned_django_streams.append(stream_source)
            return django_response

        async def close_owned_stream_body(body: Any) -> None:
            """Close a discarded helper stream on the thread that created it."""
            original = getattr(body, "_bolt_original_content", None)
            content = original if original is not None else getattr(body, "content", body)
            aclose = getattr(content, "aclose", None)
            if aclose is not None:
                close_result = aclose()
                if isawaitable(close_result):
                    if in_lane_mode() and _get_running_loop() is None:
                        _await_helper_result_on_bridge(close_result)
                    else:
                        await close_result
                return
            close = getattr(content, "close", None)
            if callable(close):
                # The sync view/iterator may own thread-affine resources.
                # With no loop, run the closer in this context. Under an
                # active loop, run it here too, with the loop hidden from
                # Django's ORM guard. Only an off-lane call hops.
                if in_lane_mode():
                    if _get_running_loop() is None:
                        close()
                    else:
                        run_orm_blocking(close)
                else:
                    await sync_to_async(close, thread_sensitive=True)()

        async def close_owned_django_stream(response: StreamingHttpResponse) -> None:
            """Close a discarded Django stream without firing request_finished."""
            iterator = getattr(response, "_iterator", None)
            try:
                if getattr(response, "is_async", False):
                    aclose = getattr(iterator, "aclose", None)
                    if aclose is not None:
                        close_result = aclose()
                        if isawaitable(close_result):
                            if in_lane_mode() and _get_running_loop() is None:
                                _await_helper_result_on_bridge(close_result)
                            else:
                                await close_result
            finally:
                try:
                    # A request lane owns the thread of the response. With no
                    # loop, run its sync closers in this context. Under an
                    # active loop, run them here too, with the loop hidden
                    # from Django's ORM guard.
                    if in_lane_mode():
                        if _get_running_loop() is None:
                            _close_response_resources(response)
                        else:
                            run_orm_blocking(_close_response_resources, response)
                    else:
                        await sync_to_async(_close_response_resources, thread_sensitive=True)(response)
                finally:
                    # The shortcut may reject this stream after the lane exits.
                    # Record that both iterator and response resources were
                    # already cleaned here, while the helper still owns the lane.
                    response._bolt_stream_cleanup_done = True

        stack = self.clone()
        # The hook instances are stateless across requests, as in Django: the
        # chain of this render reuses the ones of the stack.
        stack._hook_instances = self._hook_instances
        stack._create_middleware_instance(terminal)

        # process_view gets the view that this chain runs, not the route handler.
        # CsrfViewMiddleware and LoginRequiredMiddleware read its attributes.
        state = request.state

        def raise_error(exception: Exception, _request: Request):
            # A failure of the error page goes to the formatter pipeline, which
            # logs it and sends the default response. Calling the formatter of
            # the route again would render the same failing page again.
            raise exception

        async def raise_error_on_loop(exception: Exception, _request: Request):
            raise exception

        # Each helper call binds its own view and kwargs in this context. They
        # are not in request.state, which overlapping calls share.
        previous_meta = state.get("_route_meta")
        helper_state_token = _HELPER_STATE.set(helper_state)
        meta_token = _VIEW_META.set(
            {
                **(previous_meta or {}),
                "view_func": view,
                "view_kwargs": kwargs,
                "_takes_rust_answer": False,
                "_chain_error_response": raise_error,
                "_chain_error_response_on_loop": raise_error_on_loop,
            }
        )

        async def cleanup_owned_streams(final_response: Any = None) -> None:
            """Close helper streams that cannot be returned by this API."""
            final_source = getattr(final_response, "_stream_source", None)
            if isinstance(final_response, StreamingHttpResponse):
                final_source = final_response
            final_preserved = _load_preserved_body(final_response) if isinstance(final_response, HttpResponse) else None
            final_body = final_preserved[1] if final_preserved is not None else getattr(final_response, "body", None)
            final_body_kind = (
                final_preserved[0]
                if final_preserved is not None
                else getattr(final_response, "_body_kind", _BODY_BYTES)
            )

            cleanup_errors: list[BaseException] = []
            for owned_response in owned_django_streams:
                if owned_response is final_source:
                    continue
                try:
                    await close_owned_django_stream(owned_response)
                except BaseException as exc:
                    cleanup_errors.append(exc)
            for owned_body in owned_stream_bodies:
                if owned_body is final_body:
                    continue
                try:
                    await close_owned_stream_body(owned_body)
                except BaseException as exc:
                    cleanup_errors.append(exc)

            final_error: BaseException | None = None
            final_attempted = False
            if stack._needs_lane and final_source is not None:
                # Rejecting a final Django stream happens after run_with_view
                # returns. Close its iterator and registered resources now,
                # before _run_request_affine releases the lane.
                final_attempted = True
                try:
                    await close_owned_django_stream(final_source)
                except BaseException as exc:
                    final_error = exc
            elif stack._needs_lane and final_body_kind != _BODY_BYTES:
                final_attempted = True
                try:
                    await close_owned_stream_body(final_body)
                except BaseException as exc:
                    final_error = exc
                else:
                    if hasattr(final_response, "_stream_cleanup_done"):
                        final_response._stream_cleanup_done = True

            if not final_attempted and cleanup_errors:
                # A cleanup error ends this call, so the shortcut never gets
                # the final stream. Close it here instead of abandoning it.
                if final_source is not None:
                    try:
                        await close_owned_django_stream(final_source)
                    except BaseException as exc:
                        final_error = exc
                elif final_body_kind != _BODY_BYTES:
                    try:
                        await close_owned_stream_body(final_body)
                    except BaseException as exc:
                        final_error = exc
                    else:
                        if hasattr(final_response, "_stream_cleanup_done"):
                            final_response._stream_cleanup_done = True

            # Cancellation takes precedence over ordinary cleanup failures.
            for error in cleanup_errors:
                if not isinstance(error, Exception):
                    raise error
            if final_error is not None:
                if not isinstance(final_error, Exception):
                    raise final_error
                # The shortcut reports a TypeError for an unsupported stream.
                raise TypeError("cannot return a file or a stream body") from final_error
            if cleanup_errors:
                raise cleanup_errors[0]

        async def run_chain(bolt_request: Request) -> Response:
            response = None
            try:
                response = await stack._call(bolt_request, django_request)
            except BaseException:
                try:
                    await cleanup_owned_streams()
                except BaseException as cleanup_error:
                    logger.warning("Discarded helper stream cleanup failed", exc_info=True)
                    # A cancellation of the cleanup, or another non-ordinary
                    # failure, must not be replaced by the original error.
                    if not isinstance(cleanup_error, Exception):
                        raise
                raise
            await cleanup_owned_streams(response)
            return response

        # The helper is a nested render: it must run the selected stack's
        # template hooks only, not those of the route around it. The outer
        # context comes back after the helper, for the route's own response.
        stream_owners_token = _HELPER_DJANGO_STREAM_OWNERS.set(owned_django_streams)
        helper_request_token = _HELPER_DJANGO_REQUEST.set(django_request)
        hooks_token = DJANGO_HOOKS.set(None)
        try:
            if stack._needs_lane:
                response = await _run_request_affine(
                    run_chain, request, allow_loop_reads=stack._allow_loop_reads_with_lane
                )
            else:
                response = await run_chain(request)
        finally:
            DJANGO_HOOKS.reset(hooks_token)
            _HELPER_DJANGO_REQUEST.reset(helper_request_token)
            _VIEW_META.reset(meta_token)
            _HELPER_STATE.reset(helper_state_token)
            _HELPER_DJANGO_STREAM_OWNERS.reset(stream_owners_token)
        # Django's CSRF middleware stores its cookie secret and refresh flag in
        # request.META. The helper uses a private META copy, but a rotated
        # secret must reach the enclosing CsrfViewMiddleware response phase so
        # the cookie matches the token rendered by the helper view. Read the
        # request that the view got: call-only middleware can forward a copy
        # with its own META dictionary.
        csrf_request = view_requests[-1] if view_requests else django_request
        csrf_secret = csrf_request.META.get("CSRF_COOKIE")
        if csrf_secret is not None and (
            csrf_secret != initial_csrf_secret or csrf_request.META.get("CSRF_COOKIE_NEEDS_UPDATE")
        ):
            # The selected response carries the secret as its cookie, or as a
            # private header when CSRF_USE_SESSIONS sends no cookie. The
            # enclosing response phase aligns its request with it, so a
            # discarded helper response cannot overwrite the selected one.
            _ensure_csrf_cookie(csrf_request, response)
            # The base tells the enclosing phase whether it used its token
            # later, so a stale helper secret cannot replace a newer one.
            base_needs = "1" if initial_csrf_needs else "0"
            carrier = f"{initial_csrf_secret or ''}:{base_needs}:{csrf_secret}"
            if isinstance(response, HttpResponse):
                response[_CSRF_REFRESH_HEADER] = carrier
            else:
                response.headers[_CSRF_REFRESH_HEADER] = carrier

        if isinstance(response, (HttpResponse, StreamingHttpResponse)):
            # The stack has no middleware, so _call returned the view's own response.
            return _to_bolt_response(response)
        return response

    def __repr__(self) -> str:
        names = [cls.__name__ for cls in self.middleware_classes]
        return f"DjangoMiddlewareStack([{', '.join(names)}])"


# ============================================================================
# Module-level helper functions (shared by DjangoMiddleware and DjangoMiddlewareStack)
# ============================================================================


def _to_django_request(
    request: Request, *, state: dict[str, Any] | None = None, meta: dict[str, Any] | None = None
) -> HttpRequest:
    """Convert Bolt Request to Django HttpRequest.

    Performance optimizations:
    - Reuse empty dicts/QueryDicts where possible
    - Use direct attribute assignment (faster than setattr)
    """
    django_request = _BoltHttpRequest(request.state if state is None else state)

    # Copy basic attributes (direct assignment is faster)
    django_request.method = request.method
    # Django servers give the decoded path. Rust gives the encoded one.
    path = request.path
    if "%" in path:
        # An invalid UTF-8 sequence stays percent-encoded, as in Django's WSGI handler.
        path = repercent_broken_unicode(unquote_to_bytes(path)).decode()
    django_request.path = path
    django_request.path_info = path

    # One META dict per request. Rust builds it once (REMOTE_ADDR from the
    # client-ip resolver, SERVER_NAME from Host, HTTP_* headers) and caches it,
    # so middleware writes (CSRF_COOKIE) are visible to the handler's request.META.
    # A nested helper supplies a private copy so even path normalization stays local.
    django_request.META = request.META if meta is None else meta
    if "%" in request.path:
        django_request.META["PATH_INFO"] = path

    # Django reads cookies as strings. A typed Cookie() parameter holds its
    # converted value in request.cookies, so use the strings as they arrived.
    # Note: When django_middleware is enabled, needs_cookies=True is set at registration
    # time, ensuring Rust always parses and passes cookies to Python.
    # A request that Rust built for an error has only the Cookie header, so
    # parse it here. That lets session, auth and messages read a 404 or 401.
    cookies = request.raw_cookies
    if not cookies:
        cookie_header = request.headers.get("cookie")
        if cookie_header:
            cookies = parse_cookie(cookie_header)
    django_request.COOKIES = cookies

    # Query params. Django parses the encoded query string, so a repeated key
    # keeps all its values. Rust gives one value for a key that the handler does not declare as a list.
    query_string = django_request.META["QUERY_STRING"]
    if query_string:
        django_request.GET = QueryDict(query_string, mutable=True)
    else:
        django_request.GET = _get_empty_querydict()  # Reuse singleton (no allocation)

    # Store body for raw access
    body = request.body or b""
    django_request._body = body
    # An empty body needs a stream too, so request.read() gives b"" as in Django.
    django_request._stream = io.BytesIO(body)

    # Django parses POST and FILES on first read, from the content type.
    # This gives a multipart form to CsrfViewMiddleware, as with Django.
    django_request._set_content_type_params(django_request.META)

    return django_request


def _to_django_request_with_script_name(
    request: Request, *, state: dict[str, Any] | None = None, meta: dict[str, Any] | None = None
) -> HttpRequest:
    """Convert a request of a server with ``FORCE_SCRIPT_NAME``, as Django's ``WSGIRequest`` does.

    ``request.path`` has the script name, so the Django ``path`` has it too.
    The Django ``path_info`` has no script name.
    """
    django_request = _to_django_request(request, state=state, meta=meta)
    path_info = request.path_info
    if "%" in path_info:
        # The script name has no "%" (see _script_prefix.configure), so the
        # decoded path is the script name, then the decoded path info.
        path_info = repercent_broken_unicode(unquote_to_bytes(path_info)).decode()
        django_request.META["PATH_INFO"] = path_info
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
    # Only SimpleLazyObject exposes _setupfunc. Other LazyObject subclasses
    # may implement _setup() directly; leave those objects untouched.
    setupfunc = state.get("_setupfunc")
    if setupfunc is None:
        return
    if type(setupfunc) is partial and setupfunc.func is run_orm_blocking:
        return
    # LazyObject.__setattr__ forwards names other than _wrapped to the user, which forces it.
    state["_setupfunc"] = partial(run_orm_blocking, setupfunc)


# A private header that carries a helper's CSRF refresh to the enclosing
# response phase. Rust drops it from the final response.
_CSRF_REFRESH_HEADER = "X-Bolt-Csrf-Refresh"


def _csrf_raw_cookie(secret: str) -> tuple:
    """One CSRF cookie as the raw tuple that Rust serializes."""
    return (
        django_settings.CSRF_COOKIE_NAME,
        secret,
        django_settings.CSRF_COOKIE_PATH,
        django_settings.CSRF_COOKIE_AGE,
        None,
        django_settings.CSRF_COOKIE_DOMAIN,
        bool(django_settings.CSRF_COOKIE_SECURE),
        bool(django_settings.CSRF_COOKIE_HTTPONLY),
        django_settings.CSRF_COOKIE_SAMESITE,
    )


def _add_vary_cookie(headers: Any) -> None:
    """Add Cookie to Vary, as Django's CSRF response does when it sets a cookie."""
    vary = headers.get("Vary")
    if vary is None:
        headers["Vary"] = "Cookie"
    elif "cookie" not in [part.strip().lower() for part in vary.split(",")]:
        headers["Vary"] = f"{vary}, Cookie"


def _ensure_csrf_cookie(django_request: HttpRequest, response: Any) -> None:
    """Put the request's CSRF secret on the response, as CsrfViewMiddleware would.

    A helper can rotate the token without a CsrfViewMiddleware in its own
    stack. The cookie then belongs to the helper response, not to a shared
    request META that another helper can overwrite.
    """
    secret = django_request.META.get("CSRF_COOKIE")
    if secret is None or django_settings.CSRF_USE_SESSIONS:
        return
    if isinstance(response, HttpResponse):
        morsel = response.cookies.get(django_settings.CSRF_COOKIE_NAME)
        if morsel is None:
            # Django's own attributes for the cookie and the Vary header.
            from django.middleware.csrf import CsrfViewMiddleware  # noqa: PLC0415

            CsrfViewMiddleware(lambda _request: None)._set_csrf_cookie(django_request, response)
        return
    raw = getattr(response, "_raw_cookies", None)
    if raw is None:
        return
    if not isinstance(raw, list):
        raw = list(raw)
        response._raw_cookies = raw
    if any(cookie[0] == django_settings.CSRF_COOKIE_NAME for cookie in raw):
        # A response hook already chose a cookie. Do not replace it.
        return
    raw.append(_csrf_raw_cookie(secret))
    _add_vary_cookie(response.headers)


def _align_csrf_cookie(django_request: HttpRequest, response: Any) -> None:
    """Make the request's CSRF secret agree with the cookie of the response.

    A helper renders a form with one secret, and its response carries that
    secret as its cookie. An enclosing response phase can still hold another
    secret, from its own token use or from a helper whose response was
    discarded. Here the response is the selected one, so its cookie wins,
    unless the enclosing request rotated the secret after the helper.
    """
    headers = getattr(response, "headers", None)
    carrier = headers.get(_CSRF_REFRESH_HEADER) if headers is not None else None
    refresh = None
    if carrier:
        from django.middleware.csrf import (  # noqa: PLC0415
            CSRF_ALLOWED_CHARS,
            CSRF_SECRET_LENGTH,
        )

        base, _, rest = carrier.partition(":")
        base_needs, _, candidate = rest.partition(":")
        if len(candidate) == CSRF_SECRET_LENGTH and all(char in CSRF_ALLOWED_CHARS for char in candidate):
            current = django_request.META.get("CSRF_COOKIE") or ""
            current_needs = bool(django_request.META.get("CSRF_COOKIE_NEEDS_UPDATE"))
            if current != base or (current_needs and base_needs != "1"):
                # The enclosing request rotated or used its token after the
                # helper, so its token is the newer one and stays.
                return
            refresh = candidate

    cookies = getattr(response, "cookies", None)
    secret = None
    if cookies is not None:
        morsel = cookies.get(django_settings.CSRF_COOKIE_NAME)
        if morsel is not None and morsel.value:
            # Only a secret, not a masked token that a template rendered or a
            # value that another cookie set.
            from django.middleware.csrf import CSRF_SECRET_LENGTH  # noqa: PLC0415

            if len(morsel.value) == CSRF_SECRET_LENGTH:
                secret = morsel.value
    if secret is None:
        secret = refresh
    if secret is not None and django_request.META.get("CSRF_COOKIE") != secret:
        django_request.META["CSRF_COOKIE"] = secret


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
    # A helper gets a private state overlay so middleware attributes cannot
    # leak into the enclosing route, including across overlapping helper calls.
    helper_state = _HELPER_STATE.get()
    state = bolt_request.state if helper_state is None else helper_state

    # Sync user (SimpleLazyObject) for sync access - this is a writable attribute on PyRequest
    user = getattr(django_request, "user", None)
    auser = getattr(django_request, "auser", None)
    if user is not None:
        # Route the helper's fresh lazy user even when Bolt keeps the
        # enclosing route's user; never preload it on the event loop.
        _route_sync_force(user)
        if _should_adopt_django_user(user, bolt_request):
            if helper_state is None:
                bolt_request.user = user
            # Sync auser (async callable) for async access via `await request.auser()`
            if auser is not None:
                state["auser"] = auser
        else:
            # Keep the Bolt-auth user. Without a state entry, request.auser
            # falls back to the async loader of that user (LazyUser.aload),
            # not to Django's session-based (anonymous) auser.
            state.pop("auser", None)
            if helper_state is not None:
                # The helper renders with this Django request. The rule kept
                # the Bolt user over Django's lazy one, so show it here too,
                # and keep auser the async form of the same user.
                django_request.user = bolt_request.user

                async def auser():
                    return bolt_request.user

                django_request.auser = auser
    elif auser is not None:
        state["auser"] = auser
        if helper_state is not None and bolt_request._has_user:
            # No AuthenticationMiddleware, but the helper template still
            # needs the authenticated Bolt identity.
            django_request.user = bolt_request.user

            async def auser():
                return bolt_request.user

            django_request.auser = auser

    # Sync session to state
    session = getattr(django_request, "session", None)
    if session is not None:
        state["session"] = session
        if helper_state is not None:
            outer_session = bolt_request.state.get("session")
            if outer_session is not None and outer_session is not session:
                # The helper gets a second store for the same session. Share
                # the request's store so its writes are not overwritten when
                # the enclosing middleware saves its own copy.
                django_request.session = outer_session
                state["session"] = outer_session

    # Sync _messages for Django's messages framework
    # This enables {% for message in messages %} in templates when using MessageMiddleware
    messages = getattr(django_request, "_messages", None)
    if messages is not None:
        state["_messages"] = messages

    # Sync other common middleware attributes to state (use getattr pattern)
    csrf_processing_done = getattr(django_request, "csrf_processing_done", None)
    if csrf_processing_done is not None:
        state["csrf_processing_done"] = csrf_processing_done

    csrf_cookie_needs_reset = getattr(django_request, "csrf_cookie_needs_reset", None)
    if csrf_cookie_needs_reset is not None:
        state["csrf_cookie_needs_reset"] = csrf_cookie_needs_reset

    # Copy custom middleware attributes, such as the ``tenant`` of
    # django-tenants. An async handler can then read them on any thread.
    for name, value in django_request.__dict__.items():
        if name not in _STANDARD_REQUEST_ATTRS and name[0] != "_":
            state[name] = value


def _extract_preserved_body(response: Any) -> tuple[int, Any] | None:
    """Return special file/stream body payloads that must survive middleware hops."""
    if not hasattr(response, "body"):
        return None
    body = response.body
    body_kind = getattr(response, "_body_kind", None)
    # A middleware can put a stream in ``body`` without changing the slot.
    # ``MiddlewareResponse.to_tuple()`` reads that as a stream, so this must too.
    if isinstance(body, StreamingResponse):
        body_kind = _BODY_STREAM
    if body_kind not in _PRESERVED_BODY_KINDS:
        return None
    return body_kind, body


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


class _TrackedSimpleCookie(SimpleCookie):
    """A SimpleCookie that records the cookie names removed from it.

    A name that is removed and set again is a new cookie, not an edit of the
    old one. The record tells the reconciliation that the old scopes are gone,
    which the final morsels alone cannot show.
    """

    def __init__(self) -> None:
        self.removed: set[str] = set()
        super().__init__()

    def clear(self) -> None:
        self.removed.update(self.keys())
        super().clear()

    def __delitem__(self, key: str) -> None:
        self.removed.add(key)
        super().__delitem__(key)

    def pop(self, key: str, *args: Any) -> Any:
        self.removed.add(key)
        return super().pop(key, *args)

    def popitem(self) -> tuple[str, Any]:
        key, value = super().popitem()
        self.removed.add(key)
        return key, value


# The attributes of a morsel that a raw cookie holds.
_COOKIE_ATTRIBUTES = ("path", "domain", "max-age", "expires", "secure", "httponly", "samesite")


def _morsel_snapshot(morsel: Any) -> dict[str, Any]:
    """The value and attributes of one morsel, to compare with a later state."""
    return {"value": morsel.value, **{attribute: morsel.get(attribute) for attribute in _COOKIE_ATTRIBUTES}}


def _changed_attributes(baseline: dict[str, Any], morsel: Any) -> set[str]:
    """The attributes of ``morsel`` that differ from its populated baseline."""
    current = _morsel_snapshot(morsel)
    return {key for key, value in current.items() if baseline.get(key) != value}


def _morsel_max_age(morsel: Any) -> int | None:
    """The Max-Age of a morsel. 0 is a value, and None or "" is no value."""
    max_age = morsel.get("max-age")
    return None if max_age in (None, "") else int(max_age)


def _morsel_tuple(morsel: Any) -> tuple:
    """One morsel as a raw cookie tuple."""
    return (
        morsel.key,
        morsel.value,
        morsel.get("path", ""),
        _morsel_max_age(morsel),
        morsel.get("expires") or None,
        morsel.get("domain") or None,
        bool(morsel.get("secure")),
        bool(morsel.get("httponly")),
        morsel.get("samesite") or None,
    )


def _merge_cookie(raw: tuple, morsel: Any, baseline: dict[str, Any]) -> tuple:
    """Overlay the attributes that middleware changed onto the original cookie.

    An attribute that did not change stays the value of the raw cookie, so an
    empty path is not normalized to "/" by SimpleCookie.
    """
    current = _morsel_snapshot(morsel)
    changed = _changed_attributes(baseline, morsel)
    if not changed:
        return raw
    name, value, path, max_age, expires, domain, secure, httponly, samesite = raw
    return (
        name,
        current["value"] if "value" in changed else value,
        (current["path"] or "") if "path" in changed else path,
        _morsel_max_age(morsel) if "max-age" in changed else max_age,
        (current["expires"] or None) if "expires" in changed else expires,
        (current["domain"] or None) if "domain" in changed else domain,
        bool(current["secure"]) if "secure" in changed else secure,
        bool(current["httponly"]) if "httponly" in changed else httponly,
        (current["samesite"] or None) if "samesite" in changed else samesite,
    )


def _initialize_morsel(morsel: Any, raw: tuple) -> None:
    """Make a reused morsel describe one raw cookie instead of an earlier one.

    SimpleCookie keeps one morsel for a name, so an attribute that a later
    cookie omits keeps the value of an earlier cookie. The raw cookie is the
    final state of the name, and the baseline that a middleware change is
    compared with.
    """
    _name, _value, path, max_age, expires, domain, secure, httponly, samesite = raw
    morsel["path"] = path or ""
    # A missing Domain is a host-only cookie, the same as an empty one.
    morsel["domain"] = domain or ""
    for attribute, value in (("max-age", max_age), ("expires", expires), ("samesite", samesite)):
        # Morsel reserves these keys with an empty default. Assign the empty
        # value to clear an inherited one, so middleware can still read it.
        morsel[attribute] = "" if value is None else value
    # "" is Django's unset default. It clears an inherited flag and stays
    # readable, where False would not compare equal to the default.
    morsel["secure"] = True if secure else ""
    morsel["httponly"] = True if httponly else ""


def _store_preserved_cookies(django_response: HttpResponse, raw_cookies: list) -> None:
    """Keep the raw cookies, which SimpleCookie cannot hold two of for one name.

    It also keeps the populated morsels and the raw cookie that each name ended
    at. SimpleCookie reuses one morsel for a name, so the last assignment keeps
    attributes that an earlier same-name cookie set. Each morsel is initialized
    from its final raw cookie, so the populated morsel is the baseline of a
    change, not an inherited cookie. The earlier scopes stay in the raw list.
    """
    origins: dict[str, int] = {}
    for index, raw in enumerate(raw_cookies):
        origins[raw[0]] = index
    for name, index in origins.items():
        morsel = django_response.cookies.get(name)
        if morsel is not None:
            _initialize_morsel(morsel, raw_cookies[index])
    populated = {name: _morsel_snapshot(morsel) for name, morsel in django_response.cookies.items()}
    setattr(django_response, _PRESERVED_COOKIES_ATTR, tuple(raw_cookies))
    setattr(django_response, _PRESERVED_COOKIES_STATE_ATTR, (populated, origins))
    setattr(django_response, _PRESERVED_COOKIES_JAR_ATTR, django_response.cookies)


def _load_cookie_tuples(django_response: HttpResponse) -> list | None:
    """Return the cookies of the response, with the duplicates that SimpleCookie loses.

    Django keys its cookies by name. The raw list of the conversion, with the
    populated morsels, is kept on the response. Only the attributes that
    middleware changed are taken from a morsel, and they go onto the raw cookie
    that the name ended at: an attribute that the morsel inherited from another
    cookie is not a change. A changed path or domain is a new cookie, and the
    old scope stays. A name that middleware removed and set again is a new
    cookie, so its old scopes do not return.
    """
    preserved = getattr(django_response, _PRESERVED_COOKIES_ATTR, None)
    if preserved is None:
        return django_cookie_tuples(django_response)
    populated, origins = getattr(django_response, _PRESERVED_COOKIES_STATE_ATTR, ({}, {}))
    jar = getattr(django_response, _PRESERVED_COOKIES_JAR_ATTR, None)
    # A replaced collection is a clear: its old names are not the new ones.
    removed = set(getattr(jar, "removed", ())) if jar is django_response.cookies else set(populated)

    # The edits use the original indices, so the removed entries stay in the
    # list until every edit is done. Filtering first would shift an index onto
    # another cookie.
    result = list(preserved)
    for name, baseline in populated.items():
        if name in removed:
            continue
        morsel = django_response.cookies.get(name)
        if morsel is None:
            continue  # Middleware removed the name.
        changed = _changed_attributes(baseline, morsel)
        target = origins.get(name)
        if not changed or target is None:
            continue
        merged = _merge_cookie(preserved[target], morsel, baseline)
        if "path" in changed or "domain" in changed:
            # A changed scope is another cookie, but it may replace a scope
            # that already exists in the preserved raw-cookie list.
            def cookie_scope(raw):
                domain = raw[5]
                # Browsers ignore a leading dot in Domain; host-only None
                # remains distinct from every explicit Domain attribute.
                normalized_domain = None if domain is None else domain.lstrip(".").lower()
                return raw[0], raw[2], normalized_domain

            destination = cookie_scope(merged)
            destination_index = next(
                (index for index in range(len(result) - 1, -1, -1) if cookie_scope(result[index]) == destination),
                None,
            )
            if destination_index is None:
                result.append(merged)
            else:
                result[destination_index] = merged
        else:
            result[target] = merged

    # A name that middleware removed is removed here, after the edits. If it was
    # set again, only the new cookie is added below.
    result = [raw for raw in result if raw[0] not in removed]

    # Cookies with a name that the conversion did not have, or that middleware
    # removed and set again.
    for name, morsel in django_response.cookies.items():
        if name not in populated or name in removed:
            result.append(_morsel_tuple(morsel))

    # A name that middleware removed from SimpleCookie is removed here too.
    result = [raw for raw in result if raw[0] in django_response.cookies]
    return result or None


def _close_response_resources(response: HttpResponse) -> None:
    """Release response resources without emitting Django's request_finished signal."""
    closers = getattr(response, "_resource_closers", None)
    if not closers:
        return
    response._resource_closers = []
    for closer in closers:
        try:
            closer()
        except Exception:
            # Keep releasing resources, but make closer failures visible.
            logger.warning("Django response resource closer failed", exc_info=True)


def _to_django_response(response: Response) -> HttpResponse:
    """Convert Bolt Response/MiddlewareResponse to Django HttpResponse.

    Also handles Django HttpResponse pass-through (from decorators like @login_required).
    A Bolt response object, such as HTML or Redirect, becomes a MiddlewareResponse first.
    """
    # Fast path: if already a Django HttpResponse, return as-is
    if isinstance(response, HttpResponse):
        return response

    if isinstance(response, StreamingHttpResponse):
        # Keep the Django stream available to middleware. The helper rejects
        # only if a stream survives the complete middleware response phase.
        return response

    if isinstance(response, (bytes, bytearray, memoryview)):
        # A raw body has no attribute that holds it.
        return HttpResponse(bytes(response), content_type="application/octet-stream")

    if response.__class__ is not MiddlewareResponse and isinstance(response, _BOLT_RESPONSE_TYPES):
        serialized = serialize_bolt_response(response)
        # SSE serialization stores its unwrapped source iterator on the stream
        # response itself. Keep that body intact for helper rejection cleanup.
        response = MiddlewareResponse.from_tuple(serialized)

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
        # The jar records a later removal, so a cleared and reset name is not
        # reconciled as an edit of the old cookie.
        django_response.cookies = _TrackedSimpleCookie()
        populate_response_cookies(django_response.cookies, raw_cookies)
        _store_preserved_cookies(django_response, raw_cookies)

    _store_preserved_body(django_response, preserved_body)
    stream_source = getattr(response, "_stream_source", None)
    if stream_source is not None:
        # The buffered body cannot iterate the stream. Keep the source on the
        # response so the caller that closes it runs the source's closers.
        django_response._bolt_stream_source = stream_source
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
    raw_cookies = _load_cookie_tuples(django_response)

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

    middleware_response = MiddlewareResponse(
        status_code=django_response.status_code,
        headers=headers,
        body=body,
        response_type=response_type,
        raw_cookies=raw_cookies,
        body_kind=body_kind,
    )
    if streaming:
        # A caller that rejects the stream closes the Django response.
        middleware_response._stream_source = django_response
    elif getattr(django_response, "_bolt_stream_source", None) is not None:
        # A buffered wrapper of a stream keeps the source for its closers.
        middleware_response._stream_source = django_response._bolt_stream_source
    return middleware_response


__all__ = ["DjangoMiddleware", "DjangoMiddlewareStack"]
