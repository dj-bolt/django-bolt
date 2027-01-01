from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import inspect
import logging
import os
import re
import threading
from collections.abc import AsyncIterator, Callable, Collection, Sequence
from contextlib import suppress
from typing import Any, get_origin, get_type_hints

# Django import - may fail if Django not configured
try:
    from django.conf import settings as django_settings
except ImportError:
    django_settings = None


# Import local modules
import django
import msgspec
from asgiref.sync import sync_to_async
from django.conf import settings as django_settings
from django.core.asgi import get_asgi_application
from django.core.exceptions import ImproperlyConfigured
from django.core.handlers.asgi import ASGIHandler
from django.core.signals import request_finished, request_started
from django.db.models import QuerySet

from . import _core, _json, _script_prefix
from ._bridge import make_bound_dispatch
from ._kwargs import (
    compile_argument_injector,
    compile_binder,
    compile_websocket_binder,
    extract_response_metadata,
    field_has_upload_file,
)
from ._urlconf import ApiURLConf, join_mount_path
from ._view_context import _current_action, _current_request
from .admin.routes import AdminRouteRegistrar
from .analysis import _never_suspends, analyze_dependency_tree, analyze_handler, annotation_globals
from .auth.backends import revocation_takes_claims
from .auth.session import auth_without_session, build_session_guard_check, session_middleware, uses_session
from .auth.user_loader import (
    LazyUser,
    resolve_user_loader,
)
from .concurrency import (
    LaneAffinityError,
    _drop_broken_connections_after_error,
    _thread_state,
    check_connections_before_sync_dispatch,
    in_lane_mode,
    release_pooled_connections_after_sync_dispatch,
    run_in_orm_executor,
    run_on_request_lane,
    run_on_worker_loop,
    sync_to_thread,
)
from .decorators import _RESPONSE_MODEL_UNSET, ActionHandler
from .dependencies import dependency_fields
from .error_handlers import (
    ErrorFormatter,
    handle_exception,
    handle_exception_with_async_formatter,
    handle_exception_with_formatter,
    http_exception_handler,
    is_server_exception,
    render_core_error,
    render_core_error_async,
)
from .exceptions import HTTPException
from .logging.config import access_log_filter_meta
from .logging.middleware import LoggingMiddleware, create_logging_middleware
from .middleware import CompressionConfig, DjangoMiddleware, DjangoMiddlewareStack
from .middleware.compiler import (
    _compile_rust_arg_bindings,
    add_optimization_flags_to_metadata,
    compile_middleware_meta,
    route_auth_backends,
)
from .middleware.compression import check_compression, compression_setting
from .middleware.django_loader import load_django_middleware
from .middleware.middleware import (
    FunctionMiddlewareSpec,
    mark_route_handler,
    normalize_middleware_specs,
    skip_middleware,
)
from .middleware_response import MiddlewareResponse
from .openapi import (
    OpenAPIConfig,
    RapidocRenderPlugin,
    RedocRenderPlugin,
    ScalarRenderPlugin,
    StoplightRenderPlugin,
    SwaggerRenderPlugin,
)
from .openapi.routes import OpenAPIRouteRegistrar
from .pagination import declared_item_type, paginate
from .responses import JSON as _JSONResponse
from .router import CLASS_VIEW, CLASS_VIEWSET, Router, _leading_slash
from .serialization import (
    _BODY_BYTES,
    _RESPONSE_META_EMPTY,
    _RESPONSE_META_JSON,
    ResponseWireV1,
    _convert_serializers,
    _extract_stream_item_type,
    _infer_wire_response_type,
    _wire_bytes,
    compile_response_handlers,
    is_response_class,
    response_with_status,
    serialize_json_data,
    serialize_json_data_sync,
    serialize_queryset,
    serialize_response,
    serialize_response_sync,
)
from .status_codes import HTTP_201_CREATED, HTTP_204_NO_CONTENT
from .typing import HandlerMetadata, HandlerPattern, cacheable_response_type
from .views import (
    APIView,
    ViewSet,
    _copy_route_middleware,
    _layer,
    _plan_request_argument,
    request_item_type,
    serializer_action_args,
)
from .websocket import mark_websocket_handler

logger = logging.getLogger(__name__)


@sync_to_async
def _start_sync_receivers(receivers, sender, scope):
    for receiver in receivers:
        receiver(signal=request_started, sender=sender, scope=scope)


async def _start_before_django_61(*, sender, scope):
    """Finish or cancel all start receivers before cleanup, as Django 6.1 does.

    Earlier Signal.asend() uses gather(), which returns on the first error
    while other receivers can still write. Keep Django's receiver selection
    and run the synchronous group on its thread before the async group.
    """
    sync_receivers, async_receivers = request_started._live_receivers(sender)
    if sync_receivers:
        await _start_sync_receivers(sync_receivers, sender, scope)
    if not async_receivers:
        return

    async def run(receiver):
        # A marked receiver can return a Task. Call it inside the group.
        await receiver(signal=request_started, sender=sender, scope=scope)

    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(run(receiver)) for receiver in async_receivers]
    except ExceptionGroup as errors:
        if len(errors.exceptions) != 1:
            raise
        error = errors.exceptions[0]
    else:
        # A task group treats a cancelled child as a normal exit.
        for task in tasks:
            task.result()
        return
    # Raising outside the group handler preserves the receiver's exception chain.
    raise error


def _middleware_names(middleware: Any) -> frozenset[str]:
    """The names that @skip_middleware can give for a middleware class or function.

    The names are ``__name__`` and the dotted path, in lower case as
    @skip_middleware keeps them. A Django middleware class can also be a dotted
    path string.
    """
    if isinstance(middleware, str):
        middleware = middleware.lower()
        return frozenset({middleware, middleware.rpartition(".")[2]})
    return frozenset({middleware.__name__.lower(), f"{middleware.__module__}.{middleware.__qualname__}".lower()})


def _revocation_handlers(backends: list[Any]) -> tuple[tuple[Callable, bool] | None, ...] | None:
    """(revoked_token_handler, takes_claims) or None for each backend of a route.

    The position in the tuple is the position of the backend in
    ``route_auth_backends()``, which Rust reports as ``auth_backend_index``.
    Two JWT backends have the same scheme name, so the scheme name cannot
    identify the backend. None when no backend has revocation.
    """
    handlers = tuple(
        (backend.revoked_token_handler, revocation_takes_claims(backend.revoked_token_handler))
        if getattr(backend, "revoked_token_handler", None) is not None
        else None
        for backend in backends
    )
    return handlers if any(handlers) else None


Response = ResponseWireV1


def _format_in_one_step(formatter: ErrorFormatter, error: Any, request: Any) -> Any:
    """Call an async formatter that does not suspend. It needs no event loop."""
    coro = formatter(error, request)
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    coro.close()
    # Unreachable: _never_suspends accepts no formatter that can suspend.
    raise RuntimeError("The error formatter awaited unexpectedly")  # pragma: no mutate


def _compile_error_formatter(formatter: ErrorFormatter | None) -> tuple[Callable | None, Callable | None]:
    """Read the kind of the formatter one time. Return its sync call and its async call.

    The sync call is for a thread with no running event loop. The async call is
    not None only for an async formatter that can suspend. Code on an event loop
    awaits it, and the sync call then waits for a worker loop.

    A formatter is async when ``inspect.iscoroutinefunction`` is true for it,
    for the function of its ``functools.partial``, or for its ``__call__``.
    A sync function that returns a coroutine is not async.
    """
    if formatter is None:
        return None, None
    function = formatter
    while isinstance(function, functools.partial):
        function = function.func
    if not inspect.iscoroutinefunction(function):
        function = type(function).__call__
        if not inspect.iscoroutinefunction(function):
            return formatter, None
    if _never_suspends(function):
        return functools.partial(_format_in_one_step, formatter), None
    return functools.partial(run_on_worker_loop, formatter), formatter


def _sync_finisher(meta: dict[str, Any], defer: Callable) -> Callable[[Any], ResponseWireV1 | Callable]:
    """Serialize the result of a sync executor, or defer a QuerySet.

    A QuerySet must load on the ORM pool, and a sync executor cannot await.
    Thus the finisher returns ``defer`` with the result bound, and Rust runs
    that call on the worker loop.
    """

    def finish(result: Any) -> ResponseWireV1 | Callable:
        if isinstance(result, QuerySet):
            return functools.partial(defer, result, meta)
        return serialize_response_sync(result, meta)

    return finish


def _fast_dict_type(meta: dict[str, Any]) -> type | tuple:
    """Return the type whose instances an executor encodes as a JSON object with no other check.

    This is ``dict``. A route with the bare response type ``list`` or ``None`` that
    validates its response refuses a dict. For it the result is ``()``: the ``isinstance``
    test of the executor is false, and the response handlers raise the error.
    Thus the rule adds no test to an executor.
    """
    return () if meta.get("response_type") in (list, type(None)) and meta["validate_response"] else dict


class _RowListMeta(type):
    def __instancecheck__(cls, value: Any) -> bool:
        return isinstance(value, list) and (not value or isinstance(value[0], (dict, msgspec.Struct)))


class _RowList(metaclass=_RowListMeta):
    """A list that the encoder can take as it is: it is empty, or it holds dicts or Structs.

    A ``list[Struct]`` route reads a list of model instances with its projector
    and loads their relations. The response handlers do this. Thus a fast
    executor of such a route encodes only a list of rows, and gives each other
    list to the response handlers.
    """


def _fast_list_type(meta: dict[str, Any]) -> type:
    """Return the list type that a fast executor encodes as it is: ``list``, or ``_RowList`` for a ``list[Struct]``."""
    return _RowList if meta.get("response_field_names") else list


def _request_only_sync_executor(is_async: bool, meta: dict[str, Any], defer: Callable) -> Callable:
    """Build the sync executor of a handler whose only parameter is the request.

    The handler must not block, and an async handler must not suspend.
    A dict result skips the serializer when the route validates no response.
    A QuerySet result loads on the ORM pool, through ``_sync_finisher``.
    """
    encode = _json._ENCODER.encode
    finish = _sync_finisher(meta, defer)
    fast_dict = _fast_dict_type(meta)

    if meta["_has_response_validation"]:
        if is_async:

            def execute(handler: Callable, request: dict[str, Any]) -> ResponseWireV1 | Callable:
                coro = handler(request)
                try:
                    coro.send(None)
                except StopIteration as stop:
                    return finish(stop.value)
                coro.close()
                # Unreachable: _never_suspends accepts no handler that can suspend.
                raise RuntimeError("Handler awaited unexpectedly in sync dispatch")  # pragma: no mutate

            return execute

        def execute(handler: Callable, request: dict[str, Any]) -> ResponseWireV1 | Callable:
            return finish(handler(request))

        return execute

    if is_async:

        def execute(handler: Callable, request: dict[str, Any]) -> ResponseWireV1 | Callable:
            coro = handler(request)
            try:
                coro.send(None)
            except StopIteration as stop:
                result = stop.value
            else:
                coro.close()
                # Unreachable: _never_suspends accepts no handler that can suspend.
                raise RuntimeError("Handler awaited unexpectedly in sync dispatch")  # pragma: no mutate
            if isinstance(result, fast_dict):
                return encode(result)
            return finish(result)

        return execute

    def execute(handler: Callable, request: dict[str, Any]) -> ResponseWireV1 | Callable:
        result = handler(request)
        if isinstance(result, fast_dict):
            return encode(result)
        return finish(result)

    return execute


def _check_wrapper_takes_handler_arguments(fn: Callable) -> None:
    """Refuse a decorated handler whose wrapper cannot take the arguments of the handler.

    Bolt reads the parameters of the wrapped function and calls the wrapper with them.
    A Django view decorator such as ``@csrf_exempt`` gives a wrapper with a
    ``(request, *args, **kwargs)`` signature. Each call of that wrapper fails
    when the handler takes no positional argument.
    """
    if not hasattr(fn, "__wrapped__"):
        return
    try:
        wrapper_sig = inspect.signature(fn, follow_wrapped=False)
    except ValueError:
        # The wrapper is an object with no signature of its own. There is nothing to compare.
        return
    handler_sig = inspect.signature(fn)
    positional = 0
    keywords: dict[str, None] = {}
    for param in handler_sig.parameters.values():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            return
        if param.kind is inspect.Parameter.KEYWORD_ONLY:
            keywords[param.name] = None
        else:
            positional += 1
    try:
        wrapper_sig.bind(*(None,) * positional, **keywords)
    except TypeError as exc:
        raise TypeError(
            f"Handler {fn.__name__}{handler_sig} has a decorator with a wrapper that takes {wrapper_sig}. "
            f"Bolt calls the wrapper with the arguments of the handler, and that call fails: {exc}. "
            f"For a Django view decorator such as @csrf_exempt, the handler must take `request` "
            f"as its first parameter."
        ) from exc


def _route_handler(fn: Any) -> Callable:
    """Return the callable that a route registers for `fn`.

    Registration reads the name, the module, the type hints and the code of a
    handler. A function or a method has them. An object with `__call__` gives
    its bound `__call__` method. A `functools.partial` has none of them, and
    its keyword arguments would become parameters that a request can set.
    """
    if isinstance(fn, functools.partial):
        raise TypeError(f"A route handler cannot be a functools.partial ({fn!r}). Register a function that calls it.")
    if inspect.isroutine(fn) or isinstance(fn, type):
        return fn
    if callable(fn):
        return fn.__call__
    raise TypeError(f"A route handler must be callable, not {type(fn).__name__} {fn!r}")


def _view_item_type(args: tuple[Any, ...]) -> Any:
    """Return the item type of a ``list`` method with ``@paginate``. The first argument is the view."""
    return request_item_type(args[0])


def _registered_view_item_type(view: ViewSet, args: tuple[Any, ...]) -> Any:
    """Return the item type of a list that ``pagination_class`` paginates. Its handler does not get the view."""
    return request_item_type(view)


def _defer_async_websocket_injector(handler: Callable, injector: Callable) -> tuple[Callable, Callable]:
    """Return a handler and a sync injector that run ``injector`` in the handler coroutine.

    The WebSocket handshake calls the injector of a route with no await. The
    returned injector only passes the request on. The returned handler awaits
    ``injector`` and then calls ``handler``.
    """

    @functools.wraps(handler)
    async def handler_with_injector(websocket: Any, request: dict[str, Any]) -> Any:
        args, kwargs = await injector(request)
        return await handler(websocket, *args, **kwargs)

    def pass_request(request: dict[str, Any]) -> tuple[tuple[Any, ...], dict[str, Any]]:
        return (request,), {}

    return handler_with_injector, pass_request


def _normalize_path(path: str, trailing_slash: str = "strip") -> str:
    """Normalize a path based on trailing slash mode.

    Args:
        path: The path to normalize
        trailing_slash: Mode for handling trailing slashes:
            - "strip": Remove trailing slashes (default)
            - "append": Add trailing slashes
            - "keep": No normalization

    Returns:
        Normalized path based on the trailing_slash mode
    """
    # Root path "/" is always kept as-is
    if not path or path == "/":
        return "/"

    if trailing_slash == "strip":
        return path.rstrip("/")
    elif trailing_slash == "append":
        return path if path.endswith("/") else path + "/"
    else:  # "keep"
        return path


def _join_viewset_path(base: str, *segments: str) -> str:
    """Add segments to the path of a viewset, with one slash between the parts.

    The result ends with a slash if the viewset path does. The `trailing_slash`
    mode of the API then normalizes it, and "keep" keeps it.
    """
    joined = "/".join((base.rstrip("/"), *segments))
    return joined + "/" if base.endswith("/") and base != "/" else joined


def _normalize_mount_prefix(path: str) -> str:
    """Normalize an ASGI mount prefix: ensure leading slash, strip trailing, reject dynamic segments."""
    mount_path = "/" + path.strip("/") if path else "/"
    if mount_path != "/" and mount_path.endswith("/"):
        mount_path = mount_path.rstrip("/")

    if "{" in mount_path or "}" in mount_path:
        raise ValueError(f"ASGI mount path must be static (no dynamic parameters), got: {mount_path}")

    return mount_path


def _routes_and_native_routes(api: BoltAPI) -> list[tuple[Any, ...]]:
    """The HTTP routes and the native routes, for the mount checks. Each has its path at index 1."""
    return [*api._routes, *api._native_routes]


def _validate_asgi_mount_conflicts(
    routes: list[tuple[Any, ...]],
    asgi_mounts: list[tuple[str, Any]],
    *,
    error_cls: type[Exception] = ValueError,
) -> None:
    """Reject duplicate ASGI mount prefixes and exact collisions with HTTP routes."""
    if not asgi_mounts:
        return

    route_paths = {route[1] for route in routes}
    seen_mounts: set[str] = set()

    for mount_prefix, _mount_app in asgi_mounts:
        if mount_prefix in seen_mounts:
            raise error_cls(f"Duplicate ASGI mount prefix: {mount_prefix}")
        seen_mounts.add(mount_prefix)

        # A mount at "/" gets only the requests that no route matches, so a route at "/" answers first.
        if mount_prefix != "/" and mount_prefix in route_paths:
            raise error_cls(
                f"ASGI mount prefix {mount_prefix} conflicts with an existing HTTP route "
                "(exact collision is not allowed)."
            )


# A TestClient puts this key in ``request.state``. The error path then keeps a server error in it.
SERVER_EXCEPTION_STATE_KEY = "_bolt_server_exception"

# RFC 9110 section 15: a final response status is from 200 to 599.
_MIN_RESPONSE_STATUS = 200
_MAX_RESPONSE_STATUS = 599

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "QUERY"})

# A path parameter with a type, for example ``{id:int}``. As the router does,
# the type is all the text after the first colon.
_TYPED_PATH_PARAM = re.compile(r"\{[^}:]*:([^}]*)\}")


def _refuse_typed_native_path_params(path: str) -> None:
    """Refuse a path parameter type other than ``path``: Bolt does not check it for a native route."""
    for param in _TYPED_PATH_PARAM.finditer(path):
        if param.group(1) != "path":
            raise ValueError(
                f"A native route does not check the type of {param.group(0)}. "
                "Remove the type, and check the value in the handler."
            )


_PATH_PARAM_NAME = re.compile(r"\{([^}:]+)")


def _refuse_mount_path_arguments(path: str, app: BoltAPI) -> None:
    """Refuse a mounted handler or dependency that takes a parameter of the mount path as an argument.

    The mounted API compiled each route and its dependencies without the mount
    path. An argument with the name of a mount path parameter thus reads the
    query, not the path. An argument with a marker, such as ``Query()``, reads
    the source of its marker on each route, so it is not refused.
    """
    names = set(_PATH_PARAM_NAME.findall(path))
    if not names:
        return
    routes = [(f"{method} {route_path}", handler_id) for method, route_path, handler_id, _handler in app._routes]
    routes.extend((f"WEBSOCKET {ws_path}", handler_id) for ws_path, handler_id, _handler in app._websocket_routes)
    for route, handler_id in routes:
        meta = app._handler_meta.get(handler_id, {})
        # dependency_fields has the request data fields of each dependency of the route, also of a nested one.
        for owner, fields in (
            ("The handler", meta.get("fields", ())),
            ("A dependency of the handler", meta.get("dependency_fields", ())),
        ):
            for field in fields:
                if (
                    field.name in names
                    and field.param is None
                    and field.source not in ("path", "request", "dependency")
                ):
                    raise ValueError(
                        f"{owner} of {route} takes the parameter {field.name!r} of the mount path {path!r} as an "
                        f"argument, and the argument reads the {field.source}. A mounted route was compiled without "
                        f"the mount path. Read the value from request.params[{field.name!r}], mark the argument "
                        "with Path(), or use a Router with this prefix."
                    )


def _refuse_repeated_path_params(path: str) -> None:
    """Refuse a path that has one parameter name two times: the router keeps one value for each name."""
    seen: set[str] = set()
    for name in _PATH_PARAM_NAME.findall(path):
        if name in seen:
            raise ValueError(
                f"The path {path!r} has the parameter {name!r} two times. Give each parameter of a path its own name."
            )
        seen.add(name)


def _validate_mcp_mount_conflicts(
    routes: list[tuple[Any, ...]],
    asgi_mounts: list[tuple[str, Any]],
    mcp_mounts: list[dict[str, Any]],
    *,
    error_cls: type[Exception] = ValueError,
) -> None:
    """Reject MCP paths that duplicate or exactly collide with another endpoint."""
    route_paths = {route[1] for route in routes}
    asgi_paths = {path for path, _app in asgi_mounts}
    seen_mcp: set[str] = set()

    for mount in mcp_mounts:
        path = mount["path"]
        if path in seen_mcp:
            raise error_cls(f"An MCP server is already mounted at {path!r} on this API")
        seen_mcp.add(path)
        if path in route_paths:
            raise error_cls(f"MCP mount path {path!r} conflicts with an existing HTTP route")
        if path in asgi_paths:
            raise error_cls(f"MCP mount path {path!r} conflicts with an existing ASGI mount")


def _rewrite_scope_for_django_mount(scope: dict[str, Any]) -> dict[str, Any]:
    """Prepend root_path to scope["path"] so Django derives path_info correctly.

    Rust `build_scope()` intentionally sets `scope["path"]` to the subpath relative
    to the mount (ASGI convention). Django's ASGI handler expects the full request
    path for URL resolution in mounted setups, so we reconstruct it here.
    """
    if scope.get("type") != "http":
        return scope

    root_path = scope.get("root_path") or ""
    if not root_path:
        return scope

    path = scope.get("path") or "/"
    if not isinstance(path, str):
        path = str(path)
    if not path.startswith("/"):
        path = "/" + path

    # Rust gives the path under the mount. A path that starts with root_path
    # again is a path of the app, such as /legacy/x under the mount /legacy.
    full_path = f"{root_path}{path}"

    raw_path_obj = scope.get("raw_path")
    raw_path: bytes
    if isinstance(raw_path_obj, memoryview):
        raw_path = raw_path_obj.tobytes()
    elif isinstance(raw_path_obj, (bytes, bytearray)):
        raw_path = bytes(raw_path_obj)
    elif isinstance(raw_path_obj, str):
        raw_path = raw_path_obj.encode("utf-8")
    else:
        raw_path = path.encode("utf-8")

    full_raw_path = root_path.encode("utf-8") + raw_path if raw_path.startswith(b"/") else full_path.encode("utf-8")

    new_scope = dict(scope)
    new_scope["path"] = full_path
    new_scope["raw_path"] = full_raw_path
    return new_scope


def _rewrite_django_mount_redirect_message(message: dict[str, Any], root_path: str) -> dict[str, Any]:
    """Prepend root_path to root-relative redirect Location headers."""
    if not root_path:
        return message

    if message.get("type") != "http.response.start":
        return message

    status = message.get("status")
    if status not in (301, 302, 303, 307, 308):
        return message

    headers = message.get("headers")
    if not isinstance(headers, (list, tuple)):
        return message

    changed = False
    rewritten: list[tuple[Any, Any]] = []

    for header_name, header_value in headers:
        name_bytes = (
            header_name.tobytes()
            if isinstance(header_name, memoryview)
            else bytes(header_name)
            if isinstance(header_name, (bytes, bytearray))
            else str(header_name).encode("latin1")
        )

        if name_bytes.lower() != b"location":
            rewritten.append((header_name, header_value))
            continue

        value_bytes = (
            header_value.tobytes()
            if isinstance(header_value, memoryview)
            else bytes(header_value)
            if isinstance(header_value, (bytes, bytearray))
            else str(header_value).encode("latin1")
        )
        location = value_bytes.decode("latin1")

        if (
            location.startswith("/")
            and not location.startswith("//")
            and not (location == root_path or location.startswith(root_path + "/"))
        ):
            location = f"{root_path}{location}"
            changed = True
            if isinstance(header_value, (memoryview, bytes, bytearray)):
                rewritten.append((header_name, location.encode("latin1")))
            else:
                rewritten.append((header_name, location))
            continue

        rewritten.append((header_name, header_value))

    if not changed:
        return message

    new_message = dict(message)
    new_message["headers"] = rewritten
    return new_message


# The path of the route for a request that matches no route. The router does
# not get this route, so no request matches the path.
_NO_ROUTE_PATH = "/__bolt_no_route__"


# A rate limit of the API counts the requests of its routes only.
@skip_middleware("rate_limit")
def _no_route(request) -> None:
    """The handler of the route for a request that matches no route.

    Rust sends such a request with its answer, and the middleware chain
    returns the answer before the handler.
    """
    raise RuntimeError("Bolt calls no handler for a request that matches no route")


class _ErrorResponseFailure(Exception):
    """Bolt met ``error`` while it built an error response inside the middleware chain."""

    def __init__(self, error: Exception):
        super().__init__(error)
        self.error = error


def _wire_from_error_parts(status: int, headers: list[tuple[str, str]], body: bytes) -> ResponseWireV1:
    """Convert error-handler parts into ResponseWireV1."""

    # Each error handler sets a content-type, and then Rust does not read the
    # response type. Rust also reads an unknown response type as octet-stream.
    custom_content_type = None  # pragma: no mutate
    custom_headers: list[tuple[str, str]] = []

    for key, value in headers:
        if key.lower() == "content-type":
            custom_content_type = value
        else:
            custom_headers.append((key, value))

    meta = (
        _infer_wire_response_type(custom_content_type) if custom_content_type else "octetstream",  # pragma: no mutate
        custom_content_type,
        custom_headers or None,
        None,
    )
    return int(status), meta, _BODY_BYTES, body


@contextlib.asynccontextmanager
async def run_lifespans(source_lifespans: list[tuple[BoltAPI, Callable]]) -> AsyncIterator[None]:
    """Enter every lifespan context in *source_lifespans*.

    Each ``(api, lifespan_ctx)`` pair is entered in order; teardown runs in
    reverse order (LIFO) via :class:`contextlib.AsyncExitStack`.
    """
    async with contextlib.AsyncExitStack() as stack:
        for api, lifespan_ctx in source_lifespans:
            await stack.enter_async_context(lifespan_ctx(api))
        yield


async def serve_with_lifespan(
    source_lifespans: list[tuple[BoltAPI, Callable]],
    server_fn: Callable,
) -> None:
    """Run *server_fn* inside every lifespan context in *source_lifespans*.

    *server_fn* is executed in a thread so the async event-loop stays free
    for lifespan teardown when the server stops.
    """
    async with run_lifespans(source_lifespans):
        await asyncio.to_thread(server_fn)


class BoltAPI:
    def __init__(
        self,
        prefix: str = "",
        trailing_slash: str = "strip",
        namespace: str | None = None,
        middleware: list[Any] | None = None,
        django_middleware: bool | list[str] | dict[str, Any] | None = None,
        enable_logging: bool = True,
        logging_config: Any | None = None,
        compression: Any | None = None,
        openapi_config: Any | None = None,
        validate_response: bool = True,
        include_in_schema: bool | None = None,
        lifespan: Callable | None = None,
        error_formatter: ErrorFormatter | None = None,
    ) -> None:
        """
        Initialize a BoltAPI instance.

        Args:
            prefix: URL prefix for all routes (e.g., "/api/v1")
            trailing_slash: How to handle trailing slashes in routes:
                - "strip": Remove trailing slashes (default, cleaner URLs)
                - "append": Add trailing slashes (Django convention)
                - "keep": No normalization, keep as registered
            namespace: Optional reverse namespace for this API's routes. When set,
                routes reverse as ``reverse("<namespace>:<name>")`` (opt-in, like a
                Django ``app_name``); when None they reverse by their bare name.
            middleware: List of Bolt middleware classes (Django-style) or
                DjangoMiddleware/DjangoMiddlewareStack wrappers
            django_middleware: Django middleware configuration. Can be:
                - True: Load all of settings.MIDDLEWARE, in order (CSRF included)
                - False/None: Don't use Django middleware
                - List[str]: Load exactly these dotted paths, in this order
                - Dict with "include"/"exclude" keys for fine control
            enable_logging: Enable request/response logging
            logging_config: Custom logging configuration
            compression: Compression configuration. Pass a `CompressionConfig`
                to override defaults. Omit (or pass `None`) to apply the default
                config. Pass `False` to disable compression entirely on this
                `BoltAPI`. Each other value raises `TypeError`.
                `settings.BOLT_COMPRESSION` takes precedence over
                this argument in production.
            openapi_config: OpenAPI documentation configuration
            validate_response: Default response validation policy for registered routes
            include_in_schema: Default OpenAPI visibility for the routes of this API.
                A route, view, or viewset that sets its own value wins. ``None``
                inherits from the API this one is mounted into. The root defaults to True.
            lifespan: Async context manager factory for startup/shutdown lifecycle.
                Receives the BoltAPI instance as argument.
            error_formatter: Callable ``(error: BoltError, request) -> Response``, sync or async.
                It formats each error response that the framework makes, from
                Rust or from Python. ``None`` keeps the ``{"detail": ...}`` body.
                Use ``django_bolt.error_handlers.problem_details`` for RFC 9457.
        """
        if trailing_slash not in ("strip", "append", "keep"):
            raise ValueError(f'trailing_slash must be "strip", "append" or "keep", not {trailing_slash!r}')
        if error_formatter is not None and not callable(error_formatter):
            raise TypeError(f"error_formatter must be callable, not {type(error_formatter).__name__}")
        self._error_formatter = error_formatter
        # The settings of this API without its routes. ``_served_at`` makes an API with them.
        self._init_kwargs: dict[str, Any] = {
            "trailing_slash": trailing_slash,
            "middleware": middleware,
            "django_middleware": django_middleware,
            "enable_logging": enable_logging,
            "logging_config": logging_config,
            "compression": compression,
            "openapi_config": openapi_config,
            "validate_response": validate_response,
            "include_in_schema": include_in_schema,
            "error_formatter": error_formatter,
        }
        self._routes: list[tuple[str, str, int, Callable]] = []
        # Handler IDs whose lane affinity error was logged with its fix, one time each.
        self._lane_affinity_hinted: set[int] = set()
        self._websocket_routes: list[tuple[str, int, Callable]] = []  # (path, handler_id, handler)
        # OPTIMIZATION: Use handler_id (int) as key instead of callable
        # Integer hashing is O(1) with minimal overhead vs callable hashing
        self._handler_meta: dict[int, HandlerMetadata] = {}
        self._handler_middleware: dict[int, dict[str, Any]] = {}  # Middleware metadata per handler
        self._next_handler_id = 0
        # Add the leading slash and remove the trailing slash.
        self.prefix = _leading_slash(prefix.rstrip("/"))
        self.trailing_slash = trailing_slash  # Mode: "strip", "append", or "keep"
        self.namespace = namespace  # Opt-in reverse namespace; see django_bolt.urls
        self._validate_response_default = validate_response
        self.include_in_schema = include_in_schema

        # Build middleware list: Django middleware first, then custom middleware
        self._middleware = []

        # Load Django middleware if configured
        # Store flag for optimization bypass (Django middleware needs cookies/headers)
        self._has_django_middleware = bool(django_middleware)
        if django_middleware:
            self._middleware.extend(load_django_middleware(django_middleware))

        # Add custom middleware
        if middleware:
            self._middleware.extend(normalize_middleware_specs(middleware, context="api"))
        self._has_python_global_middleware = any(self._is_python_middleware_spec(spec) for spec in self._middleware)
        self._has_django_wrapper_middleware = any(
            isinstance(spec, (DjangoMiddleware, DjangoMiddlewareStack)) for spec in self._middleware
        )

        # Logging configuration (opt-in, setup happens at server startup)
        self._enable_logging = enable_logging
        self._logging_middleware = None

        if self._enable_logging:
            # Create logging middleware (actual logging setup happens at server startup)
            if logging_config is not None:
                self._logging_middleware = LoggingMiddleware(logging_config)
            else:
                # Use default logging configuration
                self._logging_middleware = create_logging_middleware()
        # Sampling and the slow-request threshold of the Rust access log. Each
        # route of this API carries them in its metadata.
        self._access_log_filter_meta = (
            access_log_filter_meta(self._logging_middleware.config) if self._logging_middleware else {}
        )

        # Compression configuration.
        # - `compression=False` → explicitly disabled (no buffered or streaming
        #   compression on this BoltAPI instance)
        # - `compression=None` (also the default when the kwarg is omitted) →
        #   default `CompressionConfig()` enabled
        # - `compression=CompressionConfig(...)` → caller-provided config
        # `settings.BOLT_COMPRESSION` overrides this at server startup
        # (see `runbolt.py`) and is mirrored by `_rust_compression_config`.
        if compression is None:
            self._compression = CompressionConfig()
        else:
            self._compression = check_compression(compression, "compression")

        # OpenAPI configuration - enabled by default with sensible defaults
        if openapi_config is None:
            # Create default OpenAPI config
            try:
                # Try to get Django project name from settings
                title = (
                    getattr(django_settings, "PROJECT_NAME", None)
                    or getattr(django_settings, "SITE_NAME", None)
                    or "API"
                    if django_settings
                    else "API"
                )
            except Exception:
                title = "API"

            self._openapi_config = OpenAPIConfig(
                title=title,
                version="1.0.0",
                path="/docs",
                render_plugins=[
                    SwaggerRenderPlugin(path="/"),
                    RedocRenderPlugin(path="/redoc"),
                    ScalarRenderPlugin(path="/scalar"),
                    RapidocRenderPlugin(path="/rapidoc"),
                    StoplightRenderPlugin(path="/stoplight"),
                ],
            )
        else:
            self._openapi_config = openapi_config

        self._openapi_schema: dict[str, Any] | None = None
        self._openapi_routes_registered = False
        # The OpenAPIConfig values and the docs routes of the test clients. They are not in _routes.
        self._client_docs_routes: tuple[Any, list[tuple[Any, ...]]] | None = None

        # Django admin configuration (controlled by --no-admin flag)
        self._admin_routes_registered = False
        self._asgi_mounts: list[tuple[str, Callable[..., Any]]] = []
        # Routers with a parent that include_router() registered, for each prefix of the call.
        self._included_child_routers: dict[str, set[Router]] = {}
        # MCP mount definitions (dicts consumed by _core.register_mcp_mounts).
        # Populated by bolt_mcp.mount_mcp; empty for APIs without MCP.
        self._mcp_mounts: list[dict[str, Any]] = []
        # (method, path, capsule) for routes served by another module's Rust handler.
        self._native_routes: list[tuple[str, str, Any]] = []
        self._asgi_mount_prefixes: set[str] = set()

        # Middleware chain (built lazily on first request)
        self._middleware_chain_built = False
        self._middleware_chain = None  # Will be the outermost middleware instance
        self._middleware_chain_lock = threading.Lock()
        # The router and route middleware chain of each route, by the id of the
        # metadata of the route. Routes that share a handler can have different
        # router middleware and different skip lists.
        self._route_executor_cache: dict[int, Callable] = {}
        # The global middleware chains of the routes that skip global middleware,
        # by the id of the middleware tuple of each route. Routes that share a
        # handler can have different skip lists.
        self._route_global_chain_cache: dict[int, Callable] = {}
        self._route_executor_lock = threading.Lock()
        # (handler_id, handler) of the route for a request that matches no route.
        # ``_no_route_handler`` makes it at the first call.
        self._no_route: tuple[int, Callable] | None = None

        # The API that owns each route that mount() or the runbolt merge copied.
        # The mount cycle check reads it.
        self._handler_api_map: dict[int, BoltAPI] = {}

        # Signal emission - disabled by default for performance
        # Enable with BOLT_EMIT_SIGNALS = True in Django settings
        self._emit_signals = getattr(django_settings, "BOLT_EMIT_SIGNALS", False) if django_settings else False
        # Lifecycle: async context manager for startup/shutdown
        self._lifespan_context: Callable | None = lifespan
        # The lifespans that a server of this API runs, in startup order: the
        # lifespan of this API, then the lifespans of the APIs that it mounts.
        self._source_lifespans: list[tuple[BoltAPI, Callable]] = [(self, lifespan)] if lifespan is not None else []

        # Signal support: wrap _dispatch when enabled
        # This is done at init time (not per-request) for zero overhead when disabled
        if self._emit_signals:
            _original_dispatch = self._dispatch
            send_start = request_started.asend if django.VERSION >= (6, 1) else _start_before_django_61

            async def _dispatch_with_signals(handler, request, handler_id=None):
                """Dispatch wrapper that emits Django signals."""
                try:
                    await send_start(
                        sender=BoltAPI,
                        scope={
                            "type": "http",
                            "method": request.method,
                            "path": request.path,
                            # Rust keeps the query and headers on every route when signals are on.
                            "query_string": request._signal_query_string,
                            "headers": request._signal_headers,
                        },
                    )
                    result = await _original_dispatch(handler, request, handler_id)
                except BaseException as error:
                    try:
                        await request_finished.asend(sender=BoltAPI)
                    except Exception as cleanup_error:
                        if error.__cause__ is None and error.__context__ is None:
                            raise error from cleanup_error
                        logger.exception("request_finished failed while handling an earlier error")
                    raise
                await request_finished.asend(sender=BoltAPI)
                return result

            self._dispatch = _dispatch_with_signals

    def _rust_compression_config(self) -> dict | None:
        """Compression config dict for Rust startup, or `None` when disabled.

        Resolution mirrors `runbolt.py` so `TestClient` / `AsyncTestClient` /
        `WebSocketTestClient` see the same compression behavior as production:

        1. If `settings.BOLT_COMPRESSION` is a `CompressionConfig`, it wins.
           A value of a wrong type raises `ImproperlyConfigured`.
        2. If `settings.BOLT_COMPRESSION` is defined and `None`/`False`, that
           explicitly disables compression.
        3. Otherwise fall back to this `BoltAPI`'s own `_compression`.
        """
        defined, config = compression_setting()
        if not defined:
            config = self._compression
        return config.to_rust_config() if config else None

    def get(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "GET",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def post(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "POST",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def put(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "PUT",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def patch(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "PATCH",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def delete(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "DELETE",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def head(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "HEAD",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def options(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "OPTIONS",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def query(
        self,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
    ):
        return self._route_decorator(
            "QUERY",
            path,
            name=name,
            response_model=response_model,
            status_code=status_code,
            validate_response=validate_response,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            response_class=response_class,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
        )

    def websocket(
        self,
        path: str,
        *,
        name: str | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        include_in_schema: bool | None = None,
    ):
        """
        Register a WebSocket endpoint with FastAPI-like syntax.

        ``tags`` sets the OpenAPI tags. Without it, the operation gets only the ``WebSocket`` tag.
        ``summary``, ``description`` and ``include_in_schema`` work as on HTTP routes.

        Usage:
            from django_bolt.websocket import WebSocket

            @api.websocket("/ws")
            async def websocket_endpoint(websocket: WebSocket):
                await websocket.accept()
                while True:
                    data = await websocket.receive_text()
                    await websocket.send_text(f"Echo: {data}")

            @api.websocket("/ws/{room_id}")
            async def room_websocket(websocket: WebSocket, room_id: str):
                await websocket.accept()
                await websocket.send_json({"room": room_id})
                async for message in websocket.iter_json():
                    await websocket.send_json({"echo": message})
        """
        return self._websocket_decorator(
            path,
            name=name,
            guards=guards,
            auth=auth,
            tags=tags,
            summary=summary,
            description=description,
            include_in_schema=include_in_schema,
        )

    def _websocket_decorator(
        self,
        path: str,
        *,
        name: str | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        include_in_schema: bool | None = None,
    ):
        """Internal decorator for WebSocket routes."""

        def decorator(fn: Callable) -> Callable:
            # Ensure handler is async
            if not inspect.iscoroutinefunction(fn):
                raise TypeError(f"WebSocket handler '{fn.__qualname__}' must be an async function")

            # Mark as WebSocket handler
            fn = mark_websocket_handler(fn)

            # Assign handler ID
            handler_id = self._next_handler_id
            self._next_handler_id += 1

            # Build full path with prefix. The server removes the trailing slash
            # of a WebSocket request path before the lookup, for each
            # trailing_slash mode. Thus the route path has no trailing slash.
            full_path = _normalize_path(f"{self.prefix}{_leading_slash(path)}", "strip")
            _refuse_repeated_path_params(full_path)

            # A config decorator that runs after this one is above it, and has no effect.
            mark_route_handler(fn)

            # Compile parameter binder for WebSocket (reuses HTTP binding logic)
            # This enables injection of path params, query params, headers, cookies
            meta = self._compile_websocket_binder(fn, full_path)
            meta["is_async"] = True
            # Rust reads this key for every route. A WebSocket route never uses it.
            meta["default_status_code"] = 200
            self._apply_dependency_tree(meta, "WEBSOCKET", full_path)

            # URL-reverse identity, same scheme as HTTP routes (see _route_decorator).
            meta["name"] = name if name is not None else fn.__name__
            meta["name_explicit"] = name is not None
            meta["namespace"] = self.namespace or ""
            meta["include_in_schema"] = include_in_schema
            if tags is not None:
                meta["openapi_tags"] = tags
            if summary is not None:
                meta["openapi_summary"] = summary
            if description is not None:
                meta["openapi_description"] = description

            # Compile optimized argument injector (same as HTTP handlers)
            injector = self._compile_argument_injector(meta)
            route_handler = fn
            if inspect.iscoroutinefunction(injector):
                # An async dependency makes the injector async. The handshake
                # calls the injector with no await.
                route_handler, injector = _defer_async_websocket_injector(fn, injector)
            meta["injector"] = injector
            meta["injector_is_async"] = False

            # Store the route
            self._websocket_routes.append((full_path, handler_id, route_handler))
            self._handler_meta[handler_id] = meta

            # Django middleware does not run on a WebSocket, so no code could
            # check the guards of a session request.
            ws_auth = auth_without_session(auth, f"WebSocket route {full_path}")

            # Compile middleware metadata for WebSocket handler
            # Always call compile_middleware_meta to pick up:
            # 1. Handler-level decorators (@rate_limit, @cors, etc.)
            # 2. Global middleware from self._middleware
            # 3. Guards and auth backends
            middleware_meta = compile_middleware_meta(
                handler=fn,
                method="WEBSOCKET",
                path=full_path,
                global_middleware=self._middleware,
                guards=guards,
                auth=ws_auth,
            )

            # Add optimization flags and the type hints of each source to middleware metadata
            # These enable Rust-side type coercion for path/query params
            middleware_meta = add_optimization_flags_to_metadata(middleware_meta, meta)

            # The handshake awaits this check before the upgrade: a revoked
            # token gets 401, as on an HTTP route.
            ws_auth_backends = route_auth_backends(ws_auth, guards)
            revocation_handlers = _revocation_handlers(ws_auth_backends)
            if revocation_handlers is not None:
                middleware_meta = middleware_meta or {}
                middleware_meta["websocket_revocation_check"] = functools.partial(
                    self._websocket_token_revoked, revocation_handlers
                )

            if middleware_meta:
                self._handler_middleware[handler_id] = middleware_meta
                # Store the auth backend instances for the OpenAPI schema: the
                # explicit ones, or the defaults that Rust gets.
                if ws_auth_backends:
                    middleware_meta["_auth_backend_instances"] = ws_auth_backends

            return fn

        def normalizing_decorator(fn: Callable):
            # Register the normalized handler. Return the object that the caller gave.
            decorator(_route_handler(fn))
            return fn

        return normalizing_decorator

    def view(
        self,
        path: str,
        *,
        name: str | None = None,
        methods: list[str] | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        status_code: int | None = None,
        validate_response: bool | None = None,
        tags: list[str] | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
        _router_defaults: dict[str, Any] | None = None,
    ):
        """
        Register a class-based view as a decorator.

        Usage:
            @api.view("/users")
            class UserView(APIView):
                async def get(self) -> list[User]:
                    return User.objects.all()[:10]

        This method discovers available HTTP method handlers from the view class
        and registers them with the router. It supports the same parameter extraction,
        dependency injection, guards, and authentication as function-based handlers.

        Args:
            path: URL path pattern (e.g., "/users/{user_id}")
            name: Optional URL-reverse name applied to every method handler (they
                share the view's path)
            methods: Optional list of HTTP methods to register (defaults to all implemented methods)
            guards: Optional per-route guard overrides (merged with class-level guards)
            auth: Optional per-route auth overrides (merged with class-level auth)
            status_code: Optional per-route status code override
            tags: Optional per-route tags override
            deprecated: True marks each operation of the view as deprecated in the OpenAPI schema

        Returns:
            Decorator function that registers the view class

        Raises:
            ValueError: If view class doesn't implement any requested methods
        """

        def decorator(view_cls: type) -> type:
            # Validate that view_cls is an APIView subclass
            if not issubclass(view_cls, APIView):
                raise TypeError(f"View class {view_cls.__name__} must inherit from APIView")

            # Determine which methods to register
            if methods is None:
                # Auto-discover all implemented methods
                available_methods = view_cls.get_allowed_methods()
                if not available_methods:
                    raise ValueError(f"View class {view_cls.__name__} does not implement any HTTP methods")
                methods_to_register = [m.lower() for m in available_methods]
            else:
                # Validate requested methods are implemented
                if not methods:
                    owner = "api" if _router_defaults is None else "router"
                    raise ValueError(
                        f"methods of @{owner}.view() is empty, so {view_cls.__name__} would have no route. "
                        "Leave out methods to register each method that the class implements."
                    )
                methods_to_register = [m.lower() for m in methods]
                available_methods = {m.lower() for m in view_cls.get_allowed_methods()}
                for method in methods_to_register:
                    if method not in available_methods:
                        raise ValueError(f"View class {view_cls.__name__} does not implement method '{method}'")

            # Class attribute is the middle layer: decorator kwarg > class > API.
            merged_include_in_schema = _layer(include_in_schema, view_cls.include_in_schema)

            # Register each method
            for method in methods_to_register:
                method_upper = method.upper()

                # Create handler using as_view()
                handler = view_cls.as_view(method)

                # Merge guards: route-level overrides class-level
                merged_guards = guards
                if merged_guards is None and hasattr(handler, "__bolt_guards__"):
                    merged_guards = handler.__bolt_guards__

                # Merge auth: route-level overrides class-level
                merged_auth = auth
                if merged_auth is None and hasattr(handler, "__bolt_auth__"):
                    merged_auth = handler.__bolt_auth__

                # Merge status_code: route-level overrides class-level
                merged_status_code = status_code
                if merged_status_code is None and hasattr(handler, "__bolt_status_code__"):
                    merged_status_code = handler.__bolt_status_code__

                merged_validate_response = validate_response
                if merged_validate_response is None:
                    merged_validate_response = getattr(handler, "validate_response", None)
                if merged_validate_response is None and hasattr(handler, "__bolt_validate_response__"):
                    merged_validate_response = handler.__bolt_validate_response__

                # A view's methods all share one path, so the name applies to each.
                # When unnamed, fall back to the verbatim class name and mark it
                # non-explicit so it can't collide-error with an explicit route.
                view_name = name if name is not None else view_cls.__name__
                route_decorator = self._class_route_decorator(
                    _router_defaults,
                    method_upper,
                    path,
                    name=view_name,
                    _name_explicit=name is not None,
                    response_model=_RESPONSE_MODEL_UNSET,  # Use method's return annotation
                    status_code=merged_status_code,
                    validate_response=merged_validate_response,
                    guards=merged_guards,
                    auth=merged_auth,
                    tags=tags,
                    include_in_schema=merged_include_in_schema,
                    deprecated=deprecated,
                )

                # Apply decorator to register the handler
                route_decorator(handler)

            # Scan for custom action methods (methods decorated with @action)
            # Note: api.view() doesn't have base path context for @action decorator
            # Custom actions with @action should use api.viewset() instead
            self._register_custom_actions(
                view_cls,
                base_path=None,
                lookup_field=None,
                base_name=None,
                include_in_schema=merged_include_in_schema,
                router_defaults=_router_defaults,
            )

            return view_cls

        return decorator

    def viewset(
        self,
        path: str,
        *,
        name: str | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        status_code: int | None = None,
        validate_response: bool | None = None,
        lookup_field: str = "pk",
        tags: list[str] | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
        _router_defaults: dict[str, Any] | None = None,
    ):
        """
        Register a ViewSet with automatic CRUD route generation as a decorator.

        Usage:
            @api.viewset("/users")
            class UserViewSet(ViewSet):
                async def list(self, request) -> list[User]:
                    return User.objects.all()[:100]

                async def retrieve(self, request, id: int) -> User:
                    return await User.objects.aget(id=id)

                @action(methods=["POST"], detail=True)
                async def activate(self, request, id: int):
                    user = await User.objects.aget(id=id)
                    user.is_active = True
                    await user.asave()
                    return user

        This method auto-generates routes for standard DRF-style actions:
        - list: GET /path (200 OK)
        - create: POST /path (201 Created)
        - retrieve: GET /path/{pk} (200 OK)
        - update: PUT /path/{pk} (200 OK)
        - partial_update: PATCH /path/{pk} (200 OK)
        - destroy: DELETE /path/{pk} (204 No Content)

        Args:
            path: Base URL path (e.g., "/users")
            name: Optional base URL-reverse name. Standard actions are named
                ``{name}-{action}`` (e.g. "user-list", "user-retrieve"); custom
                @action routes are named ``{name}-{action_name}``. When omitted,
                the base is the ViewSet class name as written, so
                ``UserViewSet`` yields "UserViewSet-list", "UserViewSet-retrieve",
                etc. -- reverse() works without an explicit name (a derived base is
                non-explicit, so it loses collisions to explicitly named routes).
            guards: Optional guards to apply to all routes. An @action that sets
                ``guards`` keeps its value.
            auth: Optional auth backends to apply to all routes. An @action that
                sets ``auth`` keeps its value.
            status_code: Optional default status code (overrides action-specific
                defaults). An @action that sets ``status_code`` keeps its value.
            validate_response: Optional response validation switch for all routes.
                An @action that sets ``validate_response`` keeps its value.
            lookup_field: Field name for object lookup (default: "pk"). It names
                the path parameter, and ``get_object()`` reads it. A value other
                than "pk" has priority over the ``lookup_field`` class attribute.
                It applies to the routes of this registration only.
            tags: Optional tags to apply to all routes. An @action that sets
                ``tags`` keeps its value.
            deprecated: True marks each operation of the viewset as deprecated in the
                OpenAPI schema. This includes its @action routes.

        Returns:
            Decorator function that registers the viewset
        """

        def decorator(viewset_cls: type[ViewSet]) -> type[ViewSet]:
            # Validate that viewset_cls is a ViewSet subclass
            if not issubclass(viewset_cls, ViewSet):
                raise TypeError(f"ViewSet class {viewset_cls.__name__} must inherit from ViewSet")

            # Use lookup_field from ViewSet class if not provided
            actual_lookup_field = lookup_field
            if actual_lookup_field == "pk" and hasattr(viewset_cls, "lookup_field"):
                actual_lookup_field = viewset_cls.lookup_field

            # The view instances of this registration get the decorator value.
            # The class attribute stays, so a second registration is independent.
            view_kwargs = (
                {} if actual_lookup_field == viewset_cls.lookup_field else {"lookup_field": actual_lookup_field}
            )

            # Reverse-name base for all generated routes. Both an explicit name and
            # the class-name fallback are used verbatim.
            vs_base = name if name is not None else viewset_cls.__name__

            # Class attribute is the middle layer: decorator kwarg > class > API.
            merged_include_in_schema = _layer(include_in_schema, viewset_cls.include_in_schema)

            # Define standard action mappings with HTTP-compliant status codes
            # Format: action_name: (method, path, default_status_code)
            action_routes = {
                # Collection routes (no pk)
                "list": ("GET", path, None),
                "create": ("POST", path, HTTP_201_CREATED),
                # Detail routes (with pk)
                "retrieve": ("GET", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), None),
                "update": ("PUT", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), None),
                "partial_update": ("PATCH", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), None),
                "destroy": ("DELETE", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), HTTP_204_NO_CONTENT),
            }

            # Register routes for each implemented action
            for action_name, (http_method, route_path, action_status_code) in action_routes.items():
                # Check if the viewset implements this action
                if not hasattr(viewset_cls, action_name):
                    continue

                # A sync action is a route too, as a sync APIView method is. An
                # attribute that is not a function, such as ``destroy = None``, is not.
                action_method = getattr(viewset_cls, action_name)
                if not inspect.isfunction(action_method):
                    continue

                # Use action name (e.g., "list") not HTTP method name (e.g., "get")
                handler = viewset_cls.as_view(http_method.lower(), action=action_name, **view_kwargs)

                # Merge guards and auth
                merged_guards = guards
                if merged_guards is None and hasattr(handler, "__bolt_guards__"):
                    merged_guards = handler.__bolt_guards__

                merged_auth = auth
                if merged_auth is None and hasattr(handler, "__bolt_auth__"):
                    merged_auth = handler.__bolt_auth__

                # Status code priority: explicit status_code param > handler attribute > action default
                merged_status_code = status_code
                if merged_status_code is None and hasattr(handler, "__bolt_status_code__"):
                    merged_status_code = handler.__bolt_status_code__
                if merged_status_code is None:
                    merged_status_code = action_status_code

                # Check for response_model on the method or original handler
                method_response_model = getattr(action_method, "response_model", _RESPONSE_MODEL_UNSET)
                if method_response_model is _RESPONSE_MODEL_UNSET:
                    original = getattr(handler, "__original_handler__", None)
                    if original is not None:
                        method_response_model = getattr(original, "response_model", _RESPONSE_MODEL_UNSET)

                # Extract response model from type hints if not already determined
                if method_response_model is _RESPONSE_MODEL_UNSET:
                    globalns = annotation_globals(handler)
                    type_hints = get_type_hints(handler, globalns=globalns, include_extras=True)
                    method_response_model = type_hints.get("return", _RESPONSE_MODEL_UNSET)

                # Fallback to the viewset's serializer class when possible, but
                # don't let dynamic runtime selection crash registration.
                has_declared_type = method_response_model is not _RESPONSE_MODEL_UNSET
                if not has_declared_type:
                    inferred_serializer = self._infer_viewset_serializer_class(
                        viewset_cls,
                        action_name if action_name == "list" else "retrieve",
                        view_kwargs,
                    )
                    if (
                        inferred_serializer is None
                        and action_name == "list"
                        and (viewset_cls.pagination_class or getattr(handler, "__paginated__", False))
                    ):
                        # The request gives the item type of a page, or a 500.
                        inferred_serializer = _RESPONSE_MODEL_UNSET
                    if inferred_serializer is not _RESPONSE_MODEL_UNSET:
                        if action_name == "list":
                            method_response_model = list[inferred_serializer]
                        elif action_name != "destroy":
                            method_response_model = inferred_serializer

                merged_validate_response = validate_response
                if merged_validate_response is None:
                    merged_validate_response = getattr(action_method, "validate_response", None)
                if merged_validate_response is None:
                    original = getattr(handler, "__original_handler__", None)
                    if original is not None:
                        merged_validate_response = getattr(original, "validate_response", None)
                if merged_validate_response is None and hasattr(handler, "__bolt_validate_response__"):
                    merged_validate_response = handler.__bolt_validate_response__

                if action_name == "list":
                    # An override can call super().list(). The view then gives the item type there too.
                    for base in viewset_cls.__mro__:
                        method = base.__dict__.get("list")
                        if (
                            hasattr(method, "__pagination_items__")
                            and not hasattr(method, "response_model")
                            and "return" not in inspect.get_annotations(method)
                        ):
                            method.__pagination_items__.resolve = _view_item_type
                    if getattr(handler, "__paginated__", False):
                        # The ViewSets that inherit the method share its function, so the
                        # view of the request gives the item type.
                        if not has_declared_type:
                            handler.__pagination_items__.resolve = _view_item_type
                    elif viewset_cls.pagination_class:
                        # Apply pagination decorator when the handler is not paginated
                        view = handler.__view_instance__
                        handler = paginate(viewset_cls.pagination_class)(handler)
                        if not has_declared_type:
                            handler.__pagination_items__.resolve = functools.partial(_registered_view_item_type, view)

                # Derive route name from the viewset base + verbatim action suffix
                # (e.g. "user-list", "user-retrieve", "user-partial_update").
                route_name = f"{vs_base}-{action_name}"

                # Generated names are non-explicit so they don't shadow or
                # collide-error with explicitly named routes.
                route_decorator = self._class_route_decorator(
                    _router_defaults,
                    http_method,
                    route_path,
                    name=route_name,
                    _name_explicit=name is not None,
                    response_model=method_response_model,
                    status_code=merged_status_code,
                    validate_response=merged_validate_response,
                    guards=merged_guards,
                    auth=merged_auth,
                    tags=tags,
                    include_in_schema=merged_include_in_schema,
                    deprecated=deprecated,
                )
                route_decorator(handler)

            # Scan for custom actions (@action decorator)
            self._register_custom_actions(
                viewset_cls,
                base_path=path,
                lookup_field=actual_lookup_field,
                include_in_schema=merged_include_in_schema,
                deprecated=deprecated,
                base_name=vs_base,
                base_name_explicit=name is not None,
                view_kwargs=view_kwargs,
                guards=guards,
                auth=auth,
                status_code=status_code,
                validate_response=validate_response,
                tags=tags,
                router_defaults=_router_defaults,
            )

            return viewset_cls

        return decorator

    def _infer_viewset_serializer_class(
        self, viewset_cls: type[ViewSet], action_name: str, view_kwargs: dict[str, Any]
    ):
        """
        Best-effort serializer inference for unannotated viewset actions.

        Use the same lookup field as the registered view. Set ``self.action``
        and pass the action if the override accepts it. There is no request.
        """
        token = _current_action.set(action_name)
        try:
            view = viewset_cls(**view_kwargs)
            return view.get_serializer_class(*serializer_action_args(viewset_cls, action_name))
        except Exception:
            # A serializer can depend on the request. Only inference may omit it.
            logger.debug("Cannot infer the serializer for %s.%s", viewset_cls.__name__, action_name, exc_info=True)
            return _RESPONSE_MODEL_UNSET
        finally:
            _current_action.reset(token)

    def _register_custom_actions(
        self,
        view_cls: type,
        base_path: str | None,
        lookup_field: str | None,
        base_name: str | None = None,
        base_name_explicit: bool = False,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
        view_kwargs: dict[str, Any] | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        status_code: int | None = None,
        validate_response: bool | None = None,
        tags: list[str] | None = None,
        router_defaults: dict[str, Any] | None = None,
    ):
        """
        Scan a ViewSet class for custom action methods and register them.

        Custom actions are methods decorated with @action decorator. For each
        option, the @action value comes first, then the registration value, then
        the class attribute.

        Args:
            view_cls: The ViewSet class to scan
            base_path: Base path for the ViewSet (e.g., "/users")
            lookup_field: Lookup field name for detail actions (e.g., "id", "pk")
            base_name: Base URL-reverse name for the viewset.
            base_name_explicit: True when the user named the viewset directly
            view_kwargs: Attributes of each view instance of this registration
            guards: Guards from the registration call
            auth: Auth backends from the registration call
            status_code: Default status code from the registration call
            validate_response: Response validation switch from the registration call
            tags: Tags from the registration call
            router_defaults: Values of the router of the class, or None
        """
        view_kwargs = view_kwargs or {}

        # Registration value first, then the class-level value (if any)
        class_auth = auth if auth is not None else getattr(view_cls, "auth", None)
        class_guards = guards if guards is not None else getattr(view_cls, "guards", None)
        class_validate_response = (
            validate_response if validate_response is not None else getattr(view_cls, "validate_response", None)
        )
        class_status_code = status_code if status_code is not None else getattr(view_cls, "status_code", None)

        # Scan all attributes in the class
        for name in dir(view_cls):
            # Skip private attributes. A method with the name of an HTTP method
            # or of a standard action is a custom action when it has @action.
            if name.startswith("_"):
                continue

            attr = getattr(view_cls, name)

            # Check if it's an ActionHandler instance (decorated with @action)
            if isinstance(attr, ActionHandler):
                # Validate that we have base_path for auto-generation
                if base_path is None:
                    owner = "api" if router_defaults is None else "router"
                    raise ValueError(
                        f"Custom action {view_cls.__name__}.{name} uses @action decorator, "
                        f"but ViewSet was registered with {owner}.view() instead of {owner}.viewset(). "
                        f"Use {owner}.viewset() for automatic action path generation."
                    )

                # Extract the unbound function from the ActionHandler
                unbound_fn = attr.fn

                # Auto-generate route path based on detail flag
                if attr.detail:
                    # Instance-level action: /base_path/{lookup_field}/action_name
                    # Example: /users/{id}/activate
                    action_path = _join_viewset_path(base_path, f"{{{lookup_field}}}", attr.path)
                else:
                    # Collection-level action: /base_path/action_name
                    # Example: /users/active
                    action_path = _join_viewset_path(base_path, attr.path)

                # Decide one time where the request is. A method with no request
                # parameter gets one in the handler signature, for `self.request`.
                sig = inspect.signature(unbound_fn)
                params, request_index, request_name, skip = _plan_request_argument(
                    list(sig.parameters.values())[1:]  # Skip 'self'
                )

                # Register route for each HTTP method
                for http_method in attr.methods:
                    # Create a wrapper that instantiates the view per request,
                    # sets the ContextVar-based request/action, and forwards.
                    is_async_method = inspect.iscoroutinefunction(unbound_fn)
                    if is_async_method:

                        async def custom_action_handler(
                            *args,
                            __unbound_fn=unbound_fn,
                            __view_cls=view_cls,
                            __view_kwargs=view_kwargs,
                            _action=name,
                            _request_index=request_index,
                            _request_name=request_name,
                            _skip=skip,
                            **kwargs,
                        ):
                            """Wrapper for custom action method."""
                            _current_action.set(_action)
                            _current_request.set(
                                args[_request_index] if _request_name is None else kwargs[_request_name]
                            )
                            view_instance = __view_cls(**__view_kwargs)
                            return await __unbound_fn(view_instance, *args[_skip:], **kwargs)
                    else:

                        def custom_action_handler(
                            *args,
                            __unbound_fn=unbound_fn,
                            __view_cls=view_cls,
                            __view_kwargs=view_kwargs,
                            _action=name,
                            _request_index=request_index,
                            _request_name=request_name,
                            _skip=skip,
                            **kwargs,
                        ):
                            """Wrapper for custom action method."""
                            _current_action.set(_action)
                            _current_request.set(
                                args[_request_index] if _request_name is None else kwargs[_request_name]
                            )
                            view_instance = __view_cls(**__view_kwargs)
                            return __unbound_fn(view_instance, *args[_skip:], **kwargs)

                    # Preserve signature and annotations from original method
                    custom_action_handler.__signature__ = sig.replace(parameters=params)
                    custom_action_handler.__annotations__ = {
                        k: v for k, v in inspect.get_annotations(unbound_fn).items() if k != "self"
                    }
                    custom_action_handler.__name__ = f"{view_cls.__name__}.{name}"
                    custom_action_handler.__doc__ = unbound_fn.__doc__
                    custom_action_handler.__module__ = unbound_fn.__module__
                    # The analysis reads the action method, not this wrapper.
                    custom_action_handler.__wrapped__ = unbound_fn
                    _copy_route_middleware(unbound_fn, custom_action_handler)
                    # A @paginate action returns the pagination envelope. The route
                    # reads these attributes to make the envelope its response type.
                    if getattr(unbound_fn, "__paginated__", False):
                        custom_action_handler.__paginated__ = True
                        custom_action_handler.__pagination_class__ = unbound_fn.__pagination_class__
                        custom_action_handler.__pagination_items__ = unbound_fn.__pagination_items__

                    # Merge class-level auth/guards with action-specific auth/guards
                    # Action-specific takes precedence if explicitly set
                    final_auth = attr.auth if attr.auth is not None else class_auth
                    final_guards = attr.guards if attr.guards is not None else class_guards
                    final_validate_response = (
                        attr.validate_response if attr.validate_response is not None else class_validate_response
                    )

                    # Derive the action's reverse name: base + suffix. Both an explicit
                    # @action(name=...) suffix and the function-name fallback are used
                    # verbatim. attr.path is the URL segment, not a name source.
                    action_suffix = attr.name if attr.name is not None else unbound_fn.__name__
                    action_route_name = f"{base_name}-{action_suffix}" if base_name else action_suffix

                    # An explicit @action(name=...) is user-intended, so the route
                    # is explicit even when the viewset base name was derived.
                    decorator = self._class_route_decorator(
                        router_defaults,
                        http_method,
                        action_path,
                        name=action_route_name,
                        _name_explicit=base_name_explicit or attr.name is not None,
                        response_model=attr.response_model,
                        status_code=attr.status_code if attr.status_code is not None else class_status_code,
                        validate_response=final_validate_response,
                        guards=final_guards,
                        auth=final_auth,
                        tags=attr.tags if attr.tags is not None else tags,
                        summary=attr.summary,
                        description=attr.description,
                        include_in_schema=include_in_schema,
                        deprecated=attr.deprecated or deprecated,
                    )
                    decorator(custom_action_handler)

    def _class_route_decorator(
        self, router_defaults: dict[str, Any] | None, method: str, path: str, **options: Any
    ) -> Callable:
        """Make the route decorator for one route of a class view.

        For a class on a router, the auth, guards and tags of the router apply
        when the registration, the class and the `@action` do not set them.
        """
        if router_defaults is not None:
            for key in ("auth", "guards", "tags"):
                if options[key] is None:
                    options[key] = router_defaults[key]
            options["_router_middleware"] = router_defaults["middleware"]
        return self._route_decorator(method, path, **options)

    def _route_decorator(
        self,
        method: str,
        path: str,
        *,
        name: str | None = None,
        response_model: Any = _RESPONSE_MODEL_UNSET,
        status_code: int | None = None,
        validate_response: bool | None = None,
        guards: list[Any] | None = None,
        auth: list[Any] | None = None,
        tags: list[str] | None = None,
        summary: str | None = None,
        description: str | None = None,
        response_class: type | None = None,
        include_in_schema: bool | None = None,
        deprecated: bool = False,
        _name_explicit: bool = True,
        _skip_prefix: bool = False,
        _router_middleware: list[Any] | None = None,
        _routable: bool = True,
    ):
        # RFC 9110 section 15: a final status is from 200 to 599. A 1xx status is interim.
        if status_code is not None and not _MIN_RESPONSE_STATUS <= int(status_code) <= _MAX_RESPONSE_STATUS:
            raise ValueError(
                f"The status_code of {method} {path} must be an int "
                f"from {_MIN_RESPONSE_STATUS} to {_MAX_RESPONSE_STATUS}, got {status_code}"
            )

        def decorator(fn: Callable):
            _check_wrapper_takes_handler_arguments(fn)

            # Detect if handler is async or sync
            is_async = inspect.iscoroutinefunction(fn)

            handler_id = self._next_handler_id
            self._next_handler_id += 1

            # Normalize path (following Starlette conventions):
            # - Empty "" becomes "/"
            # - A path with no leading slash gets one
            # - Trailing slashes are stripped (except for root "/")
            normalized_path = _leading_slash(path) or "/"

            # Apply prefix to path (conversion happens in Rust)
            # _skip_prefix is used internally for OpenAPI routes that should be at absolute paths
            if _skip_prefix:
                full_path = normalized_path
            elif self.prefix:
                full_path = self.prefix + normalized_path
            else:
                full_path = normalized_path

            # Normalize trailing slash based on setting
            full_path = _normalize_path(full_path, self.trailing_slash)
            _refuse_repeated_path_params(full_path)

            # The router does not get a route that is not routable.
            if _routable:
                self._routes.append((method, full_path, handler_id, fn))
            # A config decorator that runs after this one is above it, and has no effect.
            mark_route_handler(fn)

            # Pre-compile parameter binder (handles parameter binding only)
            meta = self._compile_binder(fn, method, full_path)

            # Store sync/async metadata
            meta["is_async"] = is_async

            # URL-reverse identity. Both a provided name and the bare fn-name fallback
            # are used verbatim (one rule, no transform — like Starlette's
            # endpoint.__name__). namespace is opt-in per BoltAPI.
            meta["name"] = name if name is not None else fn.__name__
            meta["name_explicit"] = name is not None and _name_explicit
            meta["namespace"] = self.namespace or ""

            # Django middleware gets the handler as the view in process_view. It reads
            # the flags that view decorators set, such as @csrf_exempt and @login_not_required.
            # A route that is not routable has no view, as Django finds none for a 404.
            meta["view_func"] = fn if _routable else None

            request_param_names = {
                field.name for field in meta.get("fields", []) if getattr(field, "source", None) == "request"
            }

            # Static ORM + request-component analysis at registration time.
            # A handler with only a request parameter has no fields, but the
            # analysis still needs the name to find reads of request.user.
            analyzed_request_names = request_param_names
            if not analyzed_request_names and meta["mode"] == "request_only":
                analyzed_request_names = {next(iter(meta["sig"].parameters))}
            handler_analysis = analyze_handler(fn, request_param_names=analyzed_request_names)

            if analyzed_request_names:
                if handler_analysis.analysis_failed or hasattr(fn, "__wrapped__") or hasattr(fn, "__signature__"):
                    # Wrappers and synthetic signatures can hide reads from source analysis.
                    meta["needs_body"] = True
                    meta["needs_query"] = True
                    meta["needs_headers"] = True
                    meta["needs_cookies"] = True
                else:
                    meta["needs_body"] = meta.get("needs_body", False) or handler_analysis.request_needs_body
                    meta["needs_query"] = meta.get("needs_query", False) or handler_analysis.request_needs_query
                    meta["needs_headers"] = meta.get("needs_headers", False) or handler_analysis.request_needs_headers
                    meta["needs_cookies"] = meta.get("needs_cookies", False) or handler_analysis.request_needs_cookies
            if meta["mode"] == "request_only":
                meta["needs_path_params"] = True
                meta["needs_form_parsing"] = False

            self._apply_dependency_tree(meta, method, full_path)

            # Normalize route-level middleware declared via @middleware / @cors / @rate_limit.
            # Validation happens at registration time to fail fast and deterministically.
            route_middleware = normalize_middleware_specs(
                getattr(fn, "__bolt_middleware__", []),
                context="route",
                allow_function_middleware=True,
            )
            if route_middleware or hasattr(fn, "__bolt_middleware__"):
                fn.__bolt_middleware__ = route_middleware

            router_middleware = normalize_middleware_specs(_router_middleware, context="router")

            # Remove the Python middleware that @skip_middleware names. The
            # compiler removes the Rust middleware. None keeps the shared chain
            # of the API.
            skip = getattr(fn, "__bolt_skip_middleware__", ())
            global_middleware = self._without_skipped_middleware(self._middleware, skip)
            meta["_global_middleware"] = None if global_middleware is self._middleware else tuple(global_middleware)
            router_middleware = self._without_skipped_middleware(router_middleware, skip)
            route_middleware = self._without_skipped_middleware(route_middleware, skip)

            # Resolve the auth backends once (explicit > defaults), in the
            # order Rust gets them. A session backend needs Django's session
            # and auth middleware. Add the missing ones before the router middleware.
            effective_auth_backends = route_auth_backends(auth, guards)
            if uses_session(effective_auth_backends):
                router_middleware = [
                    *session_middleware(
                        [*global_middleware, *router_middleware, *route_middleware], f"{method} {full_path}"
                    ),
                    *router_middleware,
                ]

            # Django middleware can keep request state in threading.local. A sync
            # handler must then run on the thread of its request, not inline on
            # the event loop, so treat it as blocking work. The middleware can be
            # on the API, on a router, or on the route.
            has_django_middleware = self._has_django_wrapper_middleware or any(
                isinstance(spec, (DjangoMiddleware, DjangoMiddlewareStack))
                for spec in (*router_middleware, *route_middleware)
            )
            meta["is_blocking"] = handler_analysis.is_blocking or (not meta["is_async"] and has_django_middleware)

            # Determine final response type with proper priority:
            # 1. response_model parameter (explicit, takes precedence)
            # 2. sig.return_annotation (fallback if response_model not provided)
            final_response_type = None
            # Initialized here to avoid unbound variable risk in the default_status_code
            # assignment below when is_multi_response=True.
            effective_status: int | None = None
            default_code: int = 0
            route_validate_response = (
                self._validate_response_default if validate_response is None else validate_response
            )
            if response_model is not _RESPONSE_MODEL_UNSET:
                if response_model is None:
                    meta["is_multi_response"] = False
                    final_response_type = None
                elif isinstance(response_model, dict):
                    # Dict mode: per-status-code response schemas
                    # A bool is an int in Python, but it is not a status code.
                    # A key of another type, such as "404", matches no status.
                    # A response status is from 200 to 599, so a key outside this range matches no response.
                    for code in response_model:
                        if code is not ... and (isinstance(code, bool) or not isinstance(code, int)):
                            raise TypeError(
                                f"response_model has the key {code!r}. A key must be an integer status code or `...`."
                            )
                        if code is not ... and not _MIN_RESPONSE_STATUS <= code <= _MAX_RESPONSE_STATUS:
                            raise ValueError(
                                f"response_model has the key {code!r}. A status code key must be "
                                f"from {_MIN_RESPONSE_STATUS} to {_MAX_RESPONSE_STATUS}."
                            )
                    int_codes = sorted(c for c in response_model if isinstance(c, int))
                    if not int_codes:
                        raise ValueError(
                            "response_model dict must contain at least one integer "
                            "status code key (e.g. {200: Schema, ...: Fallback})"
                        )

                    meta["is_multi_response"] = True
                    response_map = {code: cacheable_response_type(tp) for code, tp in response_model.items()}
                    meta["response_map"] = response_map

                    # Pre-compute field names for each code's type, and for
                    # the ... entry, which serves each unlisted status.
                    field_names_map = {}
                    for code, resp_type in response_map.items():
                        if resp_type is not None:
                            resp_meta = extract_response_metadata(resp_type)
                            if "response_field_names" in resp_meta:
                                field_names_map[code] = resp_meta["response_field_names"]
                    if field_names_map:
                        meta["response_field_names_map"] = field_names_map

                    # Determine effective default status code
                    effective_status = status_code
                    if effective_status is None:
                        success_codes = [c for c in int_codes if 200 <= c < 300]
                        if success_codes:
                            effective_status = success_codes[0]

                    # Set response_type to default code's type (backward compat).
                    # A map with no 2xx code keeps the default status 200: a map of
                    # error types does not make an error status the default.
                    default_code = effective_status if effective_status is not None else 200
                    default_type = response_map.get(default_code)
                    if default_type is not None:
                        final_response_type = default_type
                else:
                    # Single type (existing behavior, unchanged)
                    meta["is_multi_response"] = False
                    final_response_type = cacheable_response_type(response_model)
            else:
                # No response_model - check for return annotation
                meta["is_multi_response"] = False
                # Need to resolve string annotations (from __future__ import annotations)
                globalns = annotation_globals(fn)
                type_hints = get_type_hints(fn, globalns=globalns, include_extras=True)
                final_response_type = cacheable_response_type(type_hints.get("return"))

            # Extract metadata from final type (after priority resolution)
            if final_response_type is not None:
                meta["response_type"] = final_response_type
                # Pre-compute field names for QuerySet optimization (registration time only)
                response_meta = extract_response_metadata(final_response_type)
                meta.update(response_meta)
            else:
                meta["response_type"] = None
            meta["validate_response"] = route_validate_response
            meta["response_class"] = response_class
            meta["include_in_schema"] = include_in_schema
            # Pre-compute stream annotation analysis (registration time only)
            meta["_stream_info"] = _extract_stream_item_type(meta["response_type"])

            # If handler is paginated, extract and store the item type.
            # @paginate converts each item of the page to it.
            if getattr(fn, "__paginated__", False):
                envelope = fn.__pagination_class__.response_class
                page_type = final_response_type
                if page_type is None and meta["is_multi_response"]:
                    # The ... entry serves each status that the dict does not list.
                    page_type = meta["response_map"].get(...)
                item_type = declared_item_type(page_type, envelope)
                fn.__pagination_items__.is_registered = True
                if item_type is not None:
                    if fn.__pagination_items__.resolve is None:
                        fn.__pagination_items__.declare(item_type)
                    # The wire shape is the pagination envelope, not the item
                    # list: validate and document ``response_class[item]``.
                    meta["response_type"] = envelope[item_type]
                    if meta["is_multi_response"]:
                        # OpenAPI shows the page. Runtime conversion still uses the declared status types.
                        page_code = default_code if default_type is not None else ...
                        meta["response_map"] = {**response_map, page_code: meta["response_type"]}

            # Guarantee all keys exist at registration time for direct access
            if meta["is_multi_response"]:
                meta["default_status_code"] = int(effective_status) if effective_status is not None else default_code
            else:
                meta["default_status_code"] = int(status_code) if status_code is not None else 200
            # Store OpenAPI metadata
            if tags is not None:
                meta["openapi_tags"] = tags
            if summary is not None:
                meta["openapi_summary"] = summary
            if description is not None:
                meta["openapi_description"] = description
            # Only the schema generator reads this key.
            if deprecated:
                meta["openapi_deprecated"] = True

            # Pre-compute per-status-code mini-metas at registration time.
            # Only store the 3-4 keys actually read by the serialization hot path,
            # avoiding a full dict(meta) copy (~25 keys) per status code entry.
            # Keys needed: response_type, default_status_code, is_multi_response,
            # and optionally response_field_names (for QuerySet .values() optimisation).
            if meta["is_multi_response"]:
                resolved_metas: dict[int | type(...), dict] = {}
                field_names_map = meta.get("response_field_names_map", {})
                handler_default_status = meta["default_status_code"]
                # Per-status bodies are encoded as-is, never validated.
                # The dict documents the schema only.
                if ... not in response_map:
                    response_map = {**response_map, ...: Any}
                for code, resp_type in response_map.items():
                    entry: dict = {
                        "response_type": resp_type,
                        "default_status_code": code if isinstance(code, int) else handler_default_status,
                        "validate_response": False,
                        "_stream_info": _extract_stream_item_type(resp_type),
                    }
                    if code in field_names_map:
                        entry["response_field_names"] = field_names_map[code]
                    resolved_metas[code] = entry
                meta["_resolved_metas"] = resolved_metas

            compile_response_handlers(meta)
            if meta["is_multi_response"]:
                for entry in meta["_resolved_metas"].values():
                    compile_response_handlers(entry)
                    # The data types that a (status, data) tuple encodes with no
                    # handler. A Serializer type converts its data even when the
                    # entry does not validate. The handler of an entry with row
                    # fields converts a list of model instances to them.
                    if entry["_has_response_validation"]:
                        entry["_tuple_plain_types"] = ()
                    elif "response_field_names" in entry:
                        entry["_tuple_plain_types"] = (dict,)
                    else:
                        entry["_tuple_plain_types"] = (dict, list)

            # Compile optimized argument injector (once at registration time)
            # This pre-compiles all parameter extraction logic for maximum performance
            injector = self._compile_argument_injector(meta)
            meta["injector"] = injector
            # Store whether injector is async (avoids runtime check with inspect.iscoroutinefunction)
            meta["injector_is_async"] = inspect.iscoroutinefunction(injector)
            meta["_original_fn"] = fn
            meta["_handler_executor"] = self._compile_handler_executor(meta)

            # ViewSet write actions resolve their body type from the configured
            # serializer class. Inject it as a first-class body_struct_type so
            # the OpenAPI generator and existing JSON-body machinery treat it
            # identically to a handler that declared `body: Serializer` in its
            # signature. Runtime body deserialization is unaffected because
            # there is no matching field in field_definitions.
            body_struct_type = getattr(fn, "__bolt_body_struct_type__", None)
            if body_struct_type is not None and "body_struct_type" not in meta:
                meta["body_struct_param"] = "body"
                meta["body_struct_type"] = body_struct_type

            # Preserve normalized middleware layers in handler metadata for runtime execution.
            meta["_router_middleware"] = router_middleware
            meta["_route_middleware"] = route_middleware
            meta["_has_route_python_middleware"] = any(
                not isinstance(spec, dict) for spec in [*router_middleware, *route_middleware]
            )
            # The API that runs the Python middleware of this route, or None. A
            # mounted or merged API keeps this API: the route has its middleware.
            if self._has_python_global_middleware or meta["_has_route_python_middleware"]:
                meta["_middleware_api"] = self
            else:
                meta["_middleware_api"] = None

            self._handler_meta[handler_id] = meta

            # Compile middleware metadata for this handler (including guards and auth)
            middleware_meta = compile_middleware_meta(
                fn,
                method,
                full_path,
                [*self._middleware, *router_middleware],
                guards=guards,
                auth=auth,
            )

            # Add optimization flags to middleware metadata
            # These are parsed by Rust's RouteMetadata::from_python() to skip unused parsing
            middleware_meta = add_optimization_flags_to_metadata(middleware_meta, meta)

            # Python checks the guards of a request with a session cookie,
            # after Django loads the user. See _build_route_executor.
            meta["_session_guard_check"] = build_session_guard_check(
                (middleware_meta or {}).get("guards"), effective_auth_backends, f"{method} {full_path}"
            )

            # The user loaders of THIS route's backends, by the position that
            # Rust reports as auth_backend_index. Two JWTAuthentication
            # subclasses share scheme "jwt" but can carry different get_user
            # overrides, so the scheme name cannot pick the loader.
            meta["_user_loaders"] = tuple(resolve_user_loader(backend) for backend in effective_auth_backends)
            # Rust sets an auth context only for a route with a backend. The
            # dispatch does not read the context for each other route.
            meta["_has_auth_backends"] = bool(effective_auth_backends)

            revocation_handlers = _revocation_handlers(effective_auth_backends)
            meta["_revocation_handlers"] = revocation_handlers

            # Sync dispatch bypass requires no awaits in the request flow.
            # Revocation handlers are awaited, so opt out when configured.
            can_sync_dispatch = (
                "_sync_executor" in meta
                and not meta["_has_route_python_middleware"]
                and not self._has_python_global_middleware
                and not self._has_django_middleware
                and not self._emit_signals
                and not revocation_handlers
                and meta["_session_guard_check"] is None
            )
            middleware_meta["can_sync_dispatch"] = can_sync_dispatch
            # Lane dispatch (crates/bolt-core/src/lane.rs) requires a request
            # flow with no real await.
            python_specs = [spec for spec in self._middleware if self._is_python_middleware_spec(spec)]
            can_lane_dispatch = (
                not meta["is_async"]
                and not meta["injector_is_async"]
                and bool(python_specs)
                and all(
                    isinstance(spec, (DjangoMiddleware, DjangoMiddlewareStack)) and spec.supports_lane_dispatch
                    for spec in python_specs
                )
                and not meta["_has_route_python_middleware"]
                and not self._emit_signals
                and not revocation_handlers
            )
            meta["can_lane_dispatch"] = can_lane_dispatch
            middleware_meta["can_lane_dispatch"] = can_lane_dispatch
            # A response that Rust gives before the handler then goes through
            # the Python middleware of the route: a 401 or a 403 of auth or a
            # guard, or the 404 or 405 of the route that is not routable.
            middleware_meta["runs_python_middleware"] = meta["_middleware_api"] is not None
            meta["_takes_rust_answer"] = meta["_middleware_api"] is not None and (
                not _routable or bool(effective_auth_backends) or bool(middleware_meta.get("guards"))
            )
            # Rust installs WorkerLoop as the running loop while executing the
            # trivially-async sync fast path. This keeps create_task() and
            # get_running_loop() valid even when the coroutine never awaits.
            middleware_meta["is_async"] = meta["is_async"]

            # Python middleware requires every request part regardless of handler params.
            # Django middleware needs cookies/headers (CSRF, session, auth, etc.),
            # the query (request.GET, QUERY_STRING and get_full_path() for redirects),
            # and the body (CsrfViewMiddleware reads the form token from request.POST).
            # Custom middleware may also inspect headers for routing, auth, etc.
            if (
                self._has_django_middleware
                or self._has_python_global_middleware
                or meta["_has_route_python_middleware"]
            ):
                middleware_meta["needs_cookies"] = True
                middleware_meta["needs_headers"] = True
                middleware_meta["needs_query"] = True
                middleware_meta["needs_body"] = True
            elif self._emit_signals:
                # The scope of request_started has the query string and the headers.
                middleware_meta["needs_headers"] = True
                middleware_meta["needs_query"] = True
            elif "rust_arg_bindings" in middleware_meta:
                # Rust binds every argument from its own request maps, so the
                # Python source dicts have no reader. Rust then does not build them.
                middleware_meta["prebind_only"] = True

            middleware_meta.update(self._access_log_filter_meta)

            if middleware_meta:
                self._handler_middleware[handler_id] = middleware_meta
                # The OpenAPI schema reads the backend instances.
                if effective_auth_backends:
                    middleware_meta["_auth_backend_instances"] = effective_auth_backends

            return fn

        def normalizing_decorator(fn: Callable):
            # Register the normalized handler. Return the object that the caller gave.
            decorator(_route_handler(fn))
            return fn

        return normalizing_decorator

    def _compile_binder(self, fn: Callable, http_method: str = "", path: str = "") -> HandlerMetadata:
        """Delegate to compile_binder in api_compilation module."""
        return compile_binder(fn, http_method, path)

    def _apply_dependency_tree(self, meta: HandlerMetadata, method: str, full_path: str) -> None:
        """Set the request data flags of a route from its whole dependency tree.

        A dependency that reads the query, a header or the body makes the route
        parse it too. The request data fields of the dependencies go into
        ``meta["dependency_fields"]``, so Rust also gets their types.
        Each dependency binder is cached by (callable, method, path). The
        argument injector of the route gets it one time, at registration.
        """

        def _compile_dep(dep_fn: Callable) -> dict[str, Any]:
            key = (dep_fn, method, full_path)
            cached = self._handler_meta.get(key)
            if cached is not None:
                return cached
            compiled = self._compile_binder(dep_fn, method, full_path)
            self._handler_meta[key] = compiled
            return compiled

        dep_needs = analyze_dependency_tree(meta, _compile_dep)
        dep_fields = dependency_fields(meta, _compile_dep)
        meta["dependency_fields"] = dep_fields
        if any(f.source == "path" for f in dep_fields):
            meta["needs_path_params"] = True
        if any(f.source in ("form", "file") for f in dep_fields):
            meta["needs_form_parsing"] = True
        if any(f.source == "file" or field_has_upload_file(f) for f in dep_fields):
            meta["has_file_uploads"] = True
        for needs_key in ("needs_body", "needs_query", "needs_headers", "needs_cookies"):
            if getattr(dep_needs, needs_key):
                meta[needs_key] = True

    def _compile_websocket_binder(self, fn: Callable, path: str) -> HandlerMetadata:
        """Delegate to compile_websocket_binder in api_compilation module."""
        return compile_websocket_binder(fn, path)

    def _compile_argument_injector(
        self, meta: HandlerMetadata
    ) -> Callable[[dict[str, Any]], tuple[list[Any], dict[str, Any]]]:
        """Delegate to compile_argument_injector in api_compilation module."""
        return compile_argument_injector(meta, self._handler_meta, self._compile_binder)

    def _compile_handler_executor(self, meta: HandlerMetadata) -> Callable[..., Any]:
        """Compile per-handler execution callable for the request hot path."""
        is_request_only = meta["mode"] == "request_only"
        is_async = meta["is_async"]
        is_blocking = meta["is_blocking"]
        injector = meta["injector"]
        injector_is_async = meta["injector_is_async"]

        # Pre-compute at registration time: can Rust ever pre-bind args into request.state?
        # When False, we skip the state.setdefault + 2 pop calls on every request.
        has_rust_prebound = bool(_compile_rust_arg_bindings(meta))

        # Argument getter used by the fast-path executors below. When Rust may
        # have prebound args into request.state, prefer them (falling back to
        # the injector when Rust bailed, e.g. a missing required param that
        # must raise the proper 422). Prebound routes keep ALL fast paths —
        # including the _sync_executor that enables Rust's sync-dispatch bypass.
        if has_rust_prebound:

            def _get_args(request: dict[str, Any]) -> tuple[Any, Any]:
                st = request.state
                pa = st.pop("_bolt_prebound_args", None)
                if pa is not None:
                    return pa, st.pop("_bolt_prebound_kwargs")
                return injector(request)
        else:
            _get_args = injector

        # Multi-response: specialize the executor at registration time so that the
        # is_multi branching never touches the hot path of normal (single-schema) routes.
        if meta.get("is_multi_response"):
            resolved_metas = meta["_resolved_metas"]
            # Registration adds a catch-all entry with the default status of the route.
            # It serves a bare return when the dict does not list that status.
            catch_all_entry = resolved_metas[...]
            default_entry = resolved_metas.get(meta["default_status_code"], catch_all_entry)

            def _lookup(code: int) -> dict:
                return resolved_metas.get(code, catch_all_entry)

            async def _dispatch_multi_async(result: Any) -> ResponseWireV1:
                # Tuple (status, data): the primary multi-response return pattern.
                if isinstance(result, tuple) and len(result) == 2:
                    code, data = result
                    if isinstance(code, int):
                        entry = _lookup(code)
                        response_type = entry["response_type"]
                        if response_type is None or data is None:
                            return _wire_bytes(code, _RESPONSE_META_EMPTY, b"")
                        if isinstance(data, entry["_tuple_plain_types"]):
                            if isinstance(data, list):
                                data = _convert_serializers(data)
                            return await serialize_json_data(data, code)
                        # A response object goes to the client with the status of the tuple.
                        if is_response_class(data.__class__):
                            return await entry["_response_type_handler"](response_with_status(data, code))
                        return await entry["_default_response_handler"](data, status_code=code)

                # JSON() with explicit status: pick schema by its status_code.
                if isinstance(result, _JSONResponse):
                    entry = _lookup(result.status_code)
                    return await entry["_response_type_handler"](result)

                # Bare dict/list or any other type: use the default status schema.
                return await serialize_response(result, default_entry)

            def _dispatch_multi_sync(result: Any) -> ResponseWireV1:
                if isinstance(result, tuple) and len(result) == 2:
                    code, data = result
                    if isinstance(code, int):
                        entry = _lookup(code)
                        response_type = entry["response_type"]
                        if response_type is None or data is None:
                            return _wire_bytes(code, _RESPONSE_META_EMPTY, b"")
                        if isinstance(data, entry["_tuple_plain_types"]):
                            if isinstance(data, list):
                                data = _convert_serializers(data)
                            return serialize_json_data_sync(data, code)
                        # A response object goes to the client with the status of the tuple.
                        if is_response_class(data.__class__):
                            return entry["_response_type_handler_sync"](response_with_status(data, code))
                        return entry["_default_response_handler_sync"](data, status_code=code)

                # JSON() with explicit status: pick schema by its status_code.
                if isinstance(result, _JSONResponse):
                    entry = _lookup(result.status_code)
                    return entry["_response_type_handler_sync"](result)

                return serialize_response_sync(result, default_entry)

            # An MCP tool call of the route serializes its result with these, as HTTP does.
            meta["_multi_response_serializers"] = (_dispatch_multi_async, _dispatch_multi_sync)

            async def execute_multi(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                # Rust sets both prebound keys or neither. It sets neither when it
                # bails, and then the injector raises the proper error.
                prebound_args = None
                if has_rust_prebound:
                    request_state = request.state
                    prebound_args = request_state.pop("_bolt_prebound_args", None)

                if prebound_args is not None:
                    args, kwargs = prebound_args, request_state.pop("_bolt_prebound_kwargs")
                elif injector_is_async:
                    args, kwargs = await injector(request)
                elif is_blocking and not is_async:
                    # The sync injector runs in the thread hop of the handler, so its
                    # sync dependencies run on that thread (the lane behind Django middleware).
                    def _run_blocking_multi_injected() -> ResponseWireV1:
                        injected_args, injected_kwargs = injector(request)
                        return _dispatch_multi_sync(handler(*injected_args, **injected_kwargs))

                    return await sync_to_thread(_run_blocking_multi_injected)
                else:
                    args, kwargs = injector(request)

                if is_async:
                    return await _dispatch_multi_async(await handler(*args, **kwargs))
                if is_blocking:
                    # ONE thread hop for handler + serialization (two hops =
                    # double executor wait + double pool contention).
                    def _run_blocking_multi() -> ResponseWireV1:
                        return _dispatch_multi_sync(handler(*args, **kwargs))

                    return await sync_to_thread(_run_blocking_multi)
                result = handler(*args, **kwargs)
                # A QuerySet from a helper loads on the ORM pool, not on the event loop.
                if isinstance(result, QuerySet) or (
                    isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], QuerySet)
                ):
                    return await run_in_orm_executor(_dispatch_multi_sync, result)
                return _dispatch_multi_sync(result)

            return execute_multi

        # A handler with only the request parameter takes the sync dispatch when it
        # cannot suspend: a sync handler that does not block, or an async one with no await.
        # Its async executor below stays for a route that the sync dispatch cannot serve.
        if is_request_only and not is_blocking and (not is_async or _never_suspends(meta["_original_fn"])):
            meta["_sync_executor"] = _request_only_sync_executor(is_async, meta, self._serialize_on_orm_pool)

        # The sync executors below finish a result that their fast checks do not
        # take. A QuerySet from a helper must still load on the ORM pool.
        _finish = _sync_finisher(meta, self._serialize_on_orm_pool)

        # Fast path: async handler (most common pattern). Rust-prebound args are
        # consumed via _get_args; routes without bindings skip the state checks.
        if not is_request_only and is_async and not is_blocking and not injector_is_async:
            default_status = meta["default_status_code"]
            has_response_validation = meta["_has_response_validation"]

            # Detect trivially-async handlers: async def with no suspension points.
            # These can be dispatched synchronously by driving the coroutine inline
            # via coro.send(None) → StopIteration, avoiding the entire async bridge.
            _trivially_async = _never_suspends(meta["_original_fn"])

            # Super-fast path: no compiled response validation → inline dict/list serialization
            # directly into the executor. Eliminates 2 async function call overheads
            # (serialize_response + serialize_json_data are both async but never suspend
            # for dict returns with no response model).
            # The no-params executors only skip the injector call. A mutant that
            # picks the other variant gives the same response.
            _is_no_params = meta.get("handler_pattern") is HandlerPattern.NO_PARAMS  # pragma: no mutate

            if not has_response_validation:
                # Bind encoder method directly — skips the `if serializer is not None`
                # check in _json.encode() on every call.
                _encode = _json._ENCODER.encode
                _meta_json = _RESPONSE_META_JSON

                # Pre-compute at registration time whether _convert_serializers can be
                # skipped. When the return type is dict, list[Struct], list[dict], etc.
                # (i.e. NOT a Bolt Serializer), the conversion is always a no-op.
                # The variants without the conversion only skip a no-op call. A mutant
                # that picks the other variant gives the same response.
                # pragma: no mutate start
                _response_type = meta.get("response_type")
                _resp_origin = get_origin(_response_type) if _response_type else None
                # A -> None route sends no list, so it has no conversion to do.
                _skip_convert = (
                    _resp_origin is list
                    or _response_type is dict
                    or _resp_origin is dict
                    or _response_type is type(None)
                )
                # pragma: no mutate end
                # Only a result of the declared container goes to the encoder here. Each
                # other result, such as a str, gets the checks of the response handlers.
                _fast_dict = _fast_dict_type(meta)
                _fast_type = _fast_list_type(meta) if _resp_origin is list else _fast_dict

                if _trivially_async:
                    # Sync executor for trivially-async handlers: drive coroutine inline.
                    # coro.send(None) immediately raises StopIteration since there are
                    # no await points. This bypasses the entire async bridge (~6-12μs).
                    if _is_no_params:
                        if _skip_convert:
                            # Ultra-fast: no params, no validation, result goes directly to encoder.
                            def execute_trivial_async_sync(
                                handler: Callable, request: dict[str, Any]
                            ) -> ResponseWireV1:
                                coro = handler()
                                try:
                                    coro.send(None)
                                except StopIteration as _e:
                                    result = _e.value
                                else:
                                    coro.close()
                                    raise RuntimeError(
                                        "Handler awaited unexpectedly in sync dispatch"  # pragma: no mutate (cannot suspend)
                                    )
                                if isinstance(result, _fast_type):
                                    return _encode(result)
                                return _finish(result)
                        else:

                            def execute_trivial_async_sync(
                                handler: Callable, request: dict[str, Any]
                            ) -> ResponseWireV1:
                                coro = handler()
                                try:
                                    coro.send(None)
                                except StopIteration as _e:
                                    result = _e.value
                                else:
                                    coro.close()
                                    raise RuntimeError(
                                        "Handler awaited unexpectedly in sync dispatch"  # pragma: no mutate (cannot suspend)
                                    )
                                if isinstance(result, _fast_dict):
                                    return _encode(result)
                                if isinstance(result, list):
                                    result = _convert_serializers(result)
                                    return _encode(result)
                                return _finish(result)
                    else:
                        if _skip_convert:

                            def execute_trivial_async_sync(
                                handler: Callable, request: dict[str, Any]
                            ) -> ResponseWireV1:
                                args, kwargs = _get_args(request)
                                coro = handler(*args, **kwargs)
                                try:
                                    coro.send(None)
                                except StopIteration as _e:
                                    result = _e.value
                                else:
                                    coro.close()
                                    raise RuntimeError(
                                        "Handler awaited unexpectedly in sync dispatch"  # pragma: no mutate (cannot suspend)
                                    )
                                if isinstance(result, _fast_type):
                                    return _encode(result)
                                return _finish(result)
                        else:

                            def execute_trivial_async_sync(
                                handler: Callable, request: dict[str, Any]
                            ) -> ResponseWireV1:
                                args, kwargs = _get_args(request)
                                coro = handler(*args, **kwargs)
                                try:
                                    coro.send(None)
                                except StopIteration as _e:
                                    result = _e.value
                                else:
                                    coro.close()
                                    raise RuntimeError(
                                        "Handler awaited unexpectedly in sync dispatch"  # pragma: no mutate (cannot suspend)
                                    )
                                if isinstance(result, _fast_dict):
                                    return _encode(result)
                                if isinstance(result, list):
                                    result = _convert_serializers(result)
                                    return _encode(result)
                                return _finish(result)

                    meta["_sync_executor"] = execute_trivial_async_sync

                if _is_no_params:
                    if _skip_convert:

                        async def execute_async_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            result = await handler()
                            if isinstance(result, _fast_type):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            return await serialize_response(result, meta)
                    else:

                        async def execute_async_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            result = await handler()
                            if isinstance(result, _fast_dict):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, list):
                                result = _convert_serializers(result)
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            return await serialize_response(result, meta)
                else:
                    if _skip_convert:

                        async def execute_async_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = await handler(*args, **kwargs)
                            if isinstance(result, _fast_type):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            return await serialize_response(result, meta)
                    else:

                        async def execute_async_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = await handler(*args, **kwargs)
                            if isinstance(result, _fast_dict):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, list):
                                result = _convert_serializers(result)
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            return await serialize_response(result, meta)

                return execute_async_dict_fast

            # Inline-encoding fast path: response_type is a plain msgspec.Struct,
            # Union of plain Structs, or list[Struct]/list[Union[Struct,...]].
            # When the handler returns an instance that already matches the
            # declared type we encode it directly via the module msgspec
            # encoder, skipping the serialize_response → data_handler →
            # validator chain. Anything else
            # (Response objects, QuerySets, generators, dicts, None,
            # Serializers, response_class overrides, ...) is delegated to
            # serialize_response so the slow path handles every edge case
            # uniformly.
            _inline_spec = meta.get("_inline_response_validator")
            if _inline_spec is not None:
                # It dumps each Serializer of the declared type before it encodes.
                _encode = meta["_inline_encode"]
                _meta_json = _RESPONSE_META_JSON
                _inline_kind, _inline_match = _inline_spec
                # A mutant of a marked line in the inline fast path only sends the
                # result to serialize_response, which gives the same response.
                _convert = msgspec.convert  # pragma: no mutate

                if _inline_kind == "struct":  # pragma: no mutate
                    _match_types = _inline_match

                    if _trivially_async:
                        # Sync executor for trivially-async handlers — drives
                        # the coroutine inline so Rust can use its sync
                        # dispatch bypass.
                        if _is_no_params:

                            def execute_trivial_async_sync_validated(
                                handler: Callable, request: dict[str, Any]
                            ) -> ResponseWireV1:
                                coro = handler()
                                try:
                                    coro.send(None)
                                except StopIteration as _e:
                                    result = _e.value
                                else:
                                    coro.close()
                                    raise RuntimeError(
                                        "Handler awaited unexpectedly in sync dispatch"  # pragma: no mutate (cannot suspend)
                                    )
                                if isinstance(result, _match_types):
                                    return _encode(result)
                                return _finish(result)
                        else:

                            def execute_trivial_async_sync_validated(
                                handler: Callable, request: dict[str, Any]
                            ) -> ResponseWireV1:
                                args, kwargs = _get_args(request)
                                coro = handler(*args, **kwargs)
                                try:
                                    coro.send(None)
                                except StopIteration as _e:
                                    result = _e.value
                                else:
                                    coro.close()
                                    raise RuntimeError(
                                        "Handler awaited unexpectedly in sync dispatch"  # pragma: no mutate (cannot suspend)
                                    )
                                if isinstance(result, _match_types):
                                    return _encode(result)
                                return _finish(result)

                        meta["_sync_executor"] = execute_trivial_async_sync_validated

                    if _is_no_params:

                        async def execute_async_inline_validated(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            result = await handler()
                            if isinstance(result, _match_types):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            return await serialize_response(result, meta)
                    else:

                        async def execute_async_inline_validated(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = await handler(*args, **kwargs)
                            if isinstance(result, _match_types):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            return await serialize_response(result, meta)

                    return execute_async_inline_validated

                # _inline_kind == "list" — bare `list` (exact type) is the only
                # shape we encode inline; QuerySets, generators, custom
                # list-like containers all fall through to serialize_response
                # so the slow path applies projection, async DB I/O wrapping,
                # auto-streaming, etc.
                _list_ann = _inline_match  # pragma: no mutate

                if _trivially_async:
                    if _is_no_params:

                        def execute_trivial_async_sync_validated(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            coro = handler()
                            try:
                                coro.send(None)
                            except StopIteration as _e:
                                result = _e.value
                            else:
                                coro.close()
                                raise RuntimeError("Handler awaited unexpectedly in sync dispatch")  # pragma: no mutate
                            if type(result) is list:  # pragma: no mutate
                                # Attr-bag elements (e.g. Django models) need
                                # the slow path's response_field_names
                                # projection; msgspec.convert can't bridge them.
                                if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                    return serialize_response_sync(result, meta)
                                try:
                                    validated = _convert(result, _list_ann)  # pragma: no mutate
                                except Exception:
                                    # A later element can need conversion by attribute. The
                                    # slow path converts it, or reports the error as a
                                    # response validation error.
                                    return serialize_response_sync(result, meta)
                                return _encode(validated)
                            return _finish(result)
                    else:

                        def execute_trivial_async_sync_validated(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            coro = handler(*args, **kwargs)
                            try:
                                coro.send(None)
                            except StopIteration as _e:
                                result = _e.value
                            else:
                                coro.close()
                                raise RuntimeError("Handler awaited unexpectedly in sync dispatch")  # pragma: no mutate
                            if type(result) is list:  # pragma: no mutate
                                # Attr-bag elements (e.g. Django models) need
                                # the slow path's response_field_names
                                # projection; msgspec.convert can't bridge them.
                                if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                    return serialize_response_sync(result, meta)
                                try:
                                    validated = _convert(result, _list_ann)  # pragma: no mutate
                                except Exception:
                                    # A later element can need conversion by attribute. The
                                    # slow path converts it, or reports the error as a
                                    # response validation error.
                                    return serialize_response_sync(result, meta)
                                return _encode(validated)
                            return _finish(result)

                    meta["_sync_executor"] = execute_trivial_async_sync_validated

                if _is_no_params:

                    async def execute_async_inline_validated(
                        handler: Callable, request: dict[str, Any]
                    ) -> ResponseWireV1:
                        result = await handler()
                        if type(result) is list:  # pragma: no mutate
                            # Attr-bag elements (e.g. Django models) need the
                            # slow path, which converts them by attribute;
                            # msgspec.convert can't bridge them.
                            if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                return await serialize_response(result, meta)
                            try:
                                validated = _convert(result, _list_ann)  # pragma: no mutate
                            except Exception:
                                # A later element can need conversion by attribute. The
                                # slow path converts it, or reports the error as a
                                # response validation error.
                                return await serialize_response(result, meta)
                            return (default_status, _meta_json, _BODY_BYTES, _encode(validated))
                        return await serialize_response(result, meta)
                else:

                    async def execute_async_inline_validated(
                        handler: Callable, request: dict[str, Any]
                    ) -> ResponseWireV1:
                        args, kwargs = _get_args(request)
                        result = await handler(*args, **kwargs)
                        if type(result) is list:  # pragma: no mutate
                            # Attr-bag elements (e.g. Django models) need the
                            # slow path, which converts them by attribute;
                            # msgspec.convert can't bridge them.
                            if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                return await serialize_response(result, meta)
                            try:
                                validated = _convert(result, _list_ann)  # pragma: no mutate
                            except Exception:
                                # A later element can need conversion by attribute. The
                                # slow path converts it, or reports the error as a
                                # response validation error.
                                return await serialize_response(result, meta)
                            return (default_status, _meta_json, _BODY_BYTES, _encode(validated))
                        return await serialize_response(result, meta)

                return execute_async_inline_validated

            if _is_no_params:

                async def execute_async_no_prebound(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                    result = await handler()
                    return await serialize_response(result, meta)
            else:

                async def execute_async_no_prebound(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                    args, kwargs = _get_args(request)
                    result = await handler(*args, **kwargs)
                    return await serialize_response(result, meta)

            return execute_async_no_prebound

        # Fast path for sync non-blocking handler (prebound-aware via _get_args).
        if not is_request_only and not is_async and not is_blocking and not injector_is_async:
            default_status = meta["default_status_code"]
            has_response_validation = meta["_has_response_validation"]
            # The no-params executors only skip the injector call. A mutant that
            # picks the other variant gives the same response.
            _is_no_params_sync = meta.get("handler_pattern") is HandlerPattern.NO_PARAMS  # pragma: no mutate

            if not has_response_validation:
                _encode = _json._ENCODER.encode
                _meta_json = _RESPONSE_META_JSON

                # The variants without the conversion only skip a no-op call. A mutant
                # that picks the other variant gives the same response.
                # pragma: no mutate start
                _response_type = meta.get("response_type")
                _resp_origin = get_origin(_response_type) if _response_type else None
                # A -> None route sends no list, so it has no conversion to do.
                _skip_convert = (
                    _resp_origin is list
                    or _response_type is dict
                    or _resp_origin is dict
                    or _response_type is type(None)
                )
                # pragma: no mutate end
                # Only a result of the declared container goes to the encoder here. Each
                # other result, such as a str, gets the checks of the response handlers.
                _fast_dict = _fast_dict_type(meta)
                _fast_type = _fast_list_type(meta) if _resp_origin is list else _fast_dict

                # Plain (non-async) sync executor for Rust sync dispatch bypass.
                # Eliminates coroutine creation + into_future_with_locals overhead.
                if _is_no_params_sync:
                    if _skip_convert:

                        def execute_sync_dict_fast_plain(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            result = handler()
                            if isinstance(result, _fast_type):
                                return _encode(result)
                            return _finish(result)
                    else:

                        def execute_sync_dict_fast_plain(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            result = handler()
                            if isinstance(result, _fast_dict):
                                return _encode(result)
                            if isinstance(result, list):
                                result = _convert_serializers(result)
                                return _encode(result)
                            return _finish(result)
                else:
                    if _skip_convert:

                        def execute_sync_dict_fast_plain(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = handler(*args, **kwargs)
                            if isinstance(result, _fast_type):
                                return _encode(result)
                            return _finish(result)
                    else:

                        def execute_sync_dict_fast_plain(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = handler(*args, **kwargs)
                            if isinstance(result, _fast_dict):
                                return _encode(result)
                            if isinstance(result, list):
                                result = _convert_serializers(result)
                                return _encode(result)
                            return _finish(result)

                meta["_sync_executor"] = execute_sync_dict_fast_plain

                if _is_no_params_sync:
                    if _skip_convert:

                        async def execute_sync_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            result = handler()
                            if isinstance(result, _fast_type):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, QuerySet):
                                return await serialize_queryset(result, meta)
                            return serialize_response_sync(result, meta)
                    else:

                        async def execute_sync_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            result = handler()
                            if isinstance(result, _fast_dict):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, list):
                                result = _convert_serializers(result)
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, QuerySet):
                                return await serialize_queryset(result, meta)
                            return serialize_response_sync(result, meta)
                else:
                    if _skip_convert:

                        async def execute_sync_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = handler(*args, **kwargs)
                            if isinstance(result, _fast_type):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, QuerySet):
                                return await serialize_queryset(result, meta)
                            return serialize_response_sync(result, meta)
                    else:

                        async def execute_sync_dict_fast(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = handler(*args, **kwargs)
                            if isinstance(result, _fast_dict):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, list):
                                result = _convert_serializers(result)
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, QuerySet):
                                return await serialize_queryset(result, meta)
                            return serialize_response_sync(result, meta)

                return execute_sync_dict_fast

            # Sync-handler inline-encoding fast path (mirrors async branch above).
            _inline_spec = meta.get("_inline_response_validator")
            if _inline_spec is not None:
                # It dumps each Serializer of the declared type before it encodes.
                _encode = meta["_inline_encode"]
                _meta_json = _RESPONSE_META_JSON
                _inline_kind, _inline_match = _inline_spec
                # A mutant of a marked line in the inline fast path only sends the
                # result to the slow path, which gives the same response.
                _convert = msgspec.convert  # pragma: no mutate

                if _inline_kind == "struct":  # pragma: no mutate
                    _match_types = _inline_match

                    if _is_no_params_sync:

                        def execute_sync_inline_validated_plain(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            result = handler()
                            if isinstance(result, _match_types):
                                return _encode(result)
                            return _finish(result)
                    else:

                        def execute_sync_inline_validated_plain(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = handler(*args, **kwargs)
                            if isinstance(result, _match_types):
                                return _encode(result)
                            return _finish(result)

                    meta["_sync_executor"] = execute_sync_inline_validated_plain

                    if _is_no_params_sync:

                        async def execute_sync_inline_validated(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            result = handler()
                            if isinstance(result, _match_types):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, QuerySet):
                                return await serialize_queryset(result, meta)
                            return serialize_response_sync(result, meta)
                    else:

                        async def execute_sync_inline_validated(
                            handler: Callable, request: dict[str, Any]
                        ) -> ResponseWireV1:
                            args, kwargs = _get_args(request)
                            result = handler(*args, **kwargs)
                            if isinstance(result, _match_types):
                                return (default_status, _meta_json, _BODY_BYTES, _encode(result))
                            if isinstance(result, QuerySet):
                                return await serialize_queryset(result, meta)
                            return serialize_response_sync(result, meta)

                    return execute_sync_inline_validated

                # _inline_kind == "list"
                _list_ann = _inline_match  # pragma: no mutate

                if _is_no_params_sync:

                    def execute_sync_inline_validated_plain(
                        handler: Callable, request: dict[str, Any]
                    ) -> ResponseWireV1:
                        result = handler()
                        if type(result) is list:  # pragma: no mutate
                            # Attr-bag elements (e.g. Django models) need the
                            # slow path, which converts them by attribute;
                            # msgspec.convert can't bridge them.
                            if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                return serialize_response_sync(result, meta)
                            try:
                                validated = _convert(result, _list_ann)  # pragma: no mutate
                            except Exception:
                                # A later element can need conversion by attribute. The
                                # slow path converts it, or reports the error as a
                                # response validation error.
                                return serialize_response_sync(result, meta)
                            return _encode(validated)
                        return _finish(result)
                else:

                    def execute_sync_inline_validated_plain(
                        handler: Callable, request: dict[str, Any]
                    ) -> ResponseWireV1:
                        args, kwargs = _get_args(request)
                        result = handler(*args, **kwargs)
                        if type(result) is list:  # pragma: no mutate
                            # Attr-bag elements (e.g. Django models) need the
                            # slow path, which converts them by attribute;
                            # msgspec.convert can't bridge them.
                            if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                return serialize_response_sync(result, meta)
                            try:
                                validated = _convert(result, _list_ann)  # pragma: no mutate
                            except Exception:
                                # A later element can need conversion by attribute. The
                                # slow path converts it, or reports the error as a
                                # response validation error.
                                return serialize_response_sync(result, meta)
                            return _encode(validated)
                        return _finish(result)

                meta["_sync_executor"] = execute_sync_inline_validated_plain

                if _is_no_params_sync:

                    async def execute_sync_inline_validated(
                        handler: Callable, request: dict[str, Any]
                    ) -> ResponseWireV1:
                        result = handler()
                        if type(result) is list:  # pragma: no mutate
                            # Attr-bag elements (e.g. Django models) need the
                            # slow path, which converts them by attribute;
                            # msgspec.convert can't bridge them.
                            if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                return serialize_response_sync(result, meta)
                            try:
                                validated = _convert(result, _list_ann)  # pragma: no mutate
                            except Exception:
                                # A later element can need conversion by attribute. The
                                # slow path converts it, or reports the error as a
                                # response validation error.
                                return serialize_response_sync(result, meta)
                            return (default_status, _meta_json, _BODY_BYTES, _encode(validated))
                        if isinstance(result, QuerySet):
                            return await serialize_queryset(result, meta)
                        return serialize_response_sync(result, meta)
                else:

                    async def execute_sync_inline_validated(
                        handler: Callable, request: dict[str, Any]
                    ) -> ResponseWireV1:
                        args, kwargs = _get_args(request)
                        result = handler(*args, **kwargs)
                        if type(result) is list:  # pragma: no mutate
                            # Attr-bag elements (e.g. Django models) need the
                            # slow path, which converts them by attribute;
                            # msgspec.convert can't bridge them.
                            if result and not isinstance(result[0], (dict, msgspec.Struct)):  # pragma: no mutate
                                return serialize_response_sync(result, meta)
                            try:
                                validated = _convert(result, _list_ann)  # pragma: no mutate
                            except Exception:
                                # A later element can need conversion by attribute. The
                                # slow path converts it, or reports the error as a
                                # response validation error.
                                return serialize_response_sync(result, meta)
                            return (default_status, _meta_json, _BODY_BYTES, _encode(validated))
                        if isinstance(result, QuerySet):
                            return await serialize_queryset(result, meta)
                        return serialize_response_sync(result, meta)

                return execute_sync_inline_validated

        async def execute(handler: Callable, request: dict[str, Any]) -> ResponseWireV1:
            if is_request_only:
                if is_async:
                    result = await handler(request)
                elif is_blocking:
                    # ONE thread hop for handler + serialization — the wire
                    # tuple comes back directly, skipping the second hop below.
                    def _run_blocking_request_only() -> ResponseWireV1:
                        return serialize_response_sync(handler(request), meta)

                    return await sync_to_thread(_run_blocking_request_only)
                else:
                    result = handler(request)
            else:
                # State dict is only touched when Rust may have prebound args —
                # all other routes skip the setdefault entirely (hot-path rule:
                # no per-request allocations that can be avoided).
                # Rust sets both prebound keys or neither. It sets neither when it
                # bails, and then the injector raises the proper error.
                prebound_args = None
                if has_rust_prebound:
                    request_state = request.state
                    prebound_args = request_state.pop("_bolt_prebound_args", None)

                if prebound_args is not None:
                    args, kwargs = prebound_args, request_state.pop("_bolt_prebound_kwargs")
                elif injector_is_async:
                    args, kwargs = await injector(request)
                elif is_blocking and not is_async:
                    # The sync injector runs in the thread hop of the handler, so its
                    # sync dependencies run on that thread (the lane behind Django middleware).
                    def _run_blocking_injected() -> ResponseWireV1:
                        injected_args, injected_kwargs = injector(request)
                        return serialize_response_sync(handler(*injected_args, **injected_kwargs), meta)

                    return await sync_to_thread(_run_blocking_injected)
                else:
                    args, kwargs = injector(request)

                if is_async:
                    result = await handler(*args, **kwargs)
                elif is_blocking:
                    # ONE thread hop for handler + serialization (previously
                    # two: one for the handler, one for serialize_response_sync).
                    def _run_blocking() -> ResponseWireV1:
                        return serialize_response_sync(handler(*args, **kwargs), meta)

                    return await sync_to_thread(_run_blocking)
                else:
                    result = handler(*args, **kwargs)

            if is_async:
                return await serialize_response(result, meta)

            if isinstance(result, QuerySet):
                return await serialize_queryset(result, meta)
            return serialize_response_sync(result, meta)

        return execute

    @property
    def _error_formatter(self) -> ErrorFormatter | None:
        """The error formatter of the API, as the app gave it."""
        return self._given_error_formatter

    @_error_formatter.setter
    def _error_formatter(self, formatter: ErrorFormatter | None) -> None:
        # The kind of the formatter is read here, one time for each formatter.
        self._given_error_formatter = formatter
        self._format_error, self._await_formatter = _compile_error_formatter(formatter)

    def _handle_http_exception(self, he: HTTPException, request: Any) -> Response:
        """Handle HTTPException and return response."""
        try:
            # Without a formatter, go straight to the handler: handle_exception
            # first reads the Django DEBUG setting, which an HTTPException does not use.
            if self._format_error is None:
                return _wire_from_error_parts(*http_exception_handler(he))
            return _wire_from_error_parts(*handle_exception_with_formatter(self._format_error, he, request))
        except Exception as error:
            self._log_error_response_failure(request, error)
            raise

    async def _error_response_on_loop(self, error: Exception, request: Any) -> Response:
        """Return the error response of an async formatter that can suspend.

        The caller is a task of an event loop. This is the form of
        ``_handle_http_exception`` and ``_handle_generic_exception`` for it.
        A sync dispatch returns this call with ``error`` bound, and Rust runs it
        on the worker loop. The caller records a server exception first, while
        it handles the exception: the log then has the traceback.
        """
        try:
            return _wire_from_error_parts(
                *await handle_exception_with_async_formatter(self._await_formatter, error, request)
            )
        except Exception as failure:
            self._log_error_response_failure(request, failure)
            raise

    def _defer_error_response(self, error: Exception, request: Any, meta: dict[str, Any]) -> Callable:
        """Return the call that Rust runs on the worker loop for the error of a sync dispatch.

        The sync dispatch closes the uploads of the request when it returns.
        The formatter runs later, and it can read an upload. Thus this call
        takes the uploads from the request state, and the deferred call closes them.
        """
        if not meta["has_file_uploads"]:
            return functools.partial(self._error_response_on_loop, error)
        return functools.partial(self._error_response_with_uploads, error, request.state.pop("_upload_files", ()))

    async def _error_response_with_uploads(self, error: Exception, uploads: Sequence[Any], request: Any) -> Response:
        """Run ``_error_response_on_loop`` with the uploads open, then close them."""
        if uploads:
            request.state["_upload_files"] = uploads
        try:
            return await self._error_response_on_loop(error, request)
        finally:
            for upload in uploads:
                # The guard keeps the response if a file fails to flush.
                with suppress(Exception):  # pragma: no mutate
                    upload.close_sync()

    async def _format_rust_answer(self, wire: Response, arguments: tuple[Any, ...]) -> Response:
        """Return the formatted form of an answer of Rust, or ``wire`` when the formatter gives none.

        Rust does not wait for an async formatter that can suspend before the
        dispatch. Thus the innermost layer of the middleware chain calls this.
        """
        if in_lane_mode():
            parts = run_on_worker_loop(render_core_error_async, self._await_formatter, arguments)
        else:
            parts = await render_core_error_async(self._await_formatter, arguments)
        return wire if parts is None else _wire_from_error_parts(*parts)

    def _log_error_response_failure(self, request: Any, error: Exception) -> None:
        """Log an error that Bolt meets while it builds an error response.

        The error then reaches Rust, which sends its own 500 response.
        """
        if self._logging_middleware:
            self._logging_middleware.log_exception(request, error, exc_info=True)

    def _rust_error_renderer(self, script_prefix: str | None = None) -> Callable | None:
        """Return the callable that formats the errors of the Rust core, or None.

        Rust calls it only when it makes an error response. With a
        ``script_prefix``, the formatter runs with that script prefix.

        A coroutine function tells Rust that the formatter is async and can
        suspend. Rust then starts each call as a task of the worker loop.
        """
        if self._format_error is None:
            return None
        if self._await_formatter is not None:
            return _script_prefix.async_entry(
                functools.partial(render_core_error_async, self._await_formatter), script_prefix
            )
        return _script_prefix.sync_entry(functools.partial(render_core_error, self._format_error), script_prefix)

    def _rust_websocket_routes(self, script_prefix: str | None = None) -> list[tuple[str, int, Callable, Any]]:
        """Return the WebSocket routes in the form of ``_core.register_websocket_routes``.

        Each route has its pre-compiled injector. With a ``script_prefix``, the
        handler and the sync dependencies of the injector run with that script prefix.
        """
        routes = []
        for path, handler_id, handler in self._websocket_routes:
            injector = self._handler_meta.get(handler_id, {}).get("injector")
            if injector is not None:
                injector = _script_prefix.sync_entry(injector, script_prefix)
            routes.append((path, handler_id, _script_prefix.async_entry(handler, script_prefix), injector))
        return routes

    def _describe_lane_affinity_error(self, error: LaneAffinityError, handler: Callable, handler_id: int) -> None:
        """Add the route and the handler to the message. In dev mode, log the fix one time per route.

        The read of ``request.user`` can be indirect, for example in a template,
        so the message must say where the request ran. This runs on the error path only.
        ``_dispatch`` catches each error, so it describes each error one time.
        """
        # Each route is in _routes, and an unwrapped handler has code. The
        # defaults keep the error path working if that ever changes.
        # pragma: no mutate start
        route = next((f"{method} {path}" for method, path, route_id, _ in self._routes if route_id == handler_id), None)
        # pragma: no mutate end
        target = inspect.unwrap(handler)
        code = getattr(target, "__code__", None)  # pragma: no mutate
        where = f"{target.__module__}.{target.__qualname__}"
        if code is not None:
            where += f" ({code.co_filename}:{code.co_firstlineno})"
        description = f"Route: {route or 'unknown'}. Handler: {where}."  # pragma: no mutate
        error.args = (f"{error.args[0]} {description}",)

        dev_mode = django_settings.DEBUG or os.environ.get("DJANGO_BOLT_DEV_WORKER") == "1"
        if dev_mode and handler_id not in self._lane_affinity_hinted:
            self._lane_affinity_hinted.add(handler_id)
            logger.warning(
                "%s reads request.user synchronously on a thread that cannot reach the request lane. %s "
                "Use `await request.auser()` or a `CurrentUser` parameter. "
                "Bolt logs this one time for each route.",
                where,
                description,
            )

    def _handle_generic_exception(self, e: Exception, request: Any) -> Response:
        """Return the error response for an unhandled exception, and log a server error.

        Bolt logs the exception when it answers it with a 5xx by default. A 4xx
        is the fault of the client, and the access log records it at WARNING.
        The ``error_formatter`` can change the response, but not this choice.
        """
        self._record_server_exception(e, request)
        try:
            # Without a formatter, the handler reads the Django DEBUG setting.
            if self._format_error is None:
                return _wire_from_error_parts(*handle_exception(e))
            return _wire_from_error_parts(*handle_exception_with_formatter(self._format_error, e, request))
        except Exception as error:
            self._log_error_response_failure(request, error)
            raise

    def _record_server_exception(self, e: Exception, request: Any) -> None:
        """Log an exception that Bolt answers with a 5xx by default, and give it to a TestClient."""
        if self._logging_middleware and is_server_exception(e):
            self._logging_middleware.log_exception(request, e)
        state = request.state
        if SERVER_EXCEPTION_STATE_KEY in state and is_server_exception(e):
            # Only a TestClient sets the key. The client raises the exception in the test.
            state[SERVER_EXCEPTION_STATE_KEY] = e

    def _chain_error_response(
        self, handler: Callable, meta: dict[str, Any], error: Exception, request: Any
    ) -> MiddlewareResponse:
        """Return the error response for an exception that reaches a Django middleware.

        Django makes the error response inside the middleware chain. The result
        is the response that ``_dispatch`` makes for the same exception.
        """
        if isinstance(error, _ErrorResponseFailure):
            # An inner Django middleware got no error response. Do not try again.
            raise error
        try:
            if isinstance(error, HTTPException):
                wire = self._handle_http_exception(error, request)
            else:
                if isinstance(error, LaneAffinityError):
                    handler_id = next(key for key, value in self._handler_meta.items() if value is meta)
                    self._describe_lane_affinity_error(error, handler, handler_id)
                # A handler that ran the ORM inline on this thread may have left
                # a dead connection behind; drop it so the next request reconnects.
                _drop_broken_connections_after_error()
                wire = self._handle_generic_exception(error, request=request)
        except Exception as failure:
            # Bolt logged the failure. ``_dispatch`` gives it to Rust, as for a route with no middleware.
            raise _ErrorResponseFailure(failure) from failure
        return MiddlewareResponse.from_tuple(wire)

    async def _chain_error_response_on_loop(
        self, handler: Callable, meta: dict[str, Any], error: Exception, request: Any
    ) -> MiddlewareResponse:
        """The form of ``_chain_error_response`` for an async formatter that can suspend.

        An async Django middleware awaits it on the event loop.
        """
        if isinstance(error, _ErrorResponseFailure):
            raise error
        try:
            if not isinstance(error, HTTPException):
                if isinstance(error, LaneAffinityError):
                    handler_id = next(key for key, value in self._handler_meta.items() if value is meta)
                    self._describe_lane_affinity_error(error, handler, handler_id)
                _drop_broken_connections_after_error()
                self._record_server_exception(error, request)
            wire = await self._error_response_on_loop(error, request)
        except Exception as failure:
            raise _ErrorResponseFailure(failure) from failure
        return MiddlewareResponse.from_tuple(wire)

    @staticmethod
    def _is_python_middleware_spec(middleware_spec: Any) -> bool:
        """Return True for middleware entries that execute in Python."""
        return not isinstance(middleware_spec, dict)

    @staticmethod
    def _without_skipped_middleware(middleware_specs: list[Any], skip: Collection[str]) -> list[Any]:
        """Return the middleware specs without the Python middleware that ``skip`` names.

        The result is ``middleware_specs`` itself when ``skip`` names none of them.

        ``skip`` holds the names of @skip_middleware. A name selects a middleware
        class, a function middleware or a Django middleware class by its
        ``__name__`` or its dotted path, in lower case. "*" selects each Python middleware of Bolt,
        but no Django middleware: a ``DjangoMiddleware`` or a class of a
        ``DjangoMiddlewareStack`` runs until a name selects it. Thus "*" cannot
        remove a CSRF check. Dict specs stay, because the compiler removes them.
        """
        if not skip:
            return middleware_specs
        skip = frozenset(skip)
        skip_all = "*" in skip
        kept: list[Any] = []
        for spec in middleware_specs:
            if isinstance(spec, dict):
                kept.append(spec)
            elif isinstance(spec, DjangoMiddleware):
                if not _middleware_names(spec.middleware_class) & skip:
                    kept.append(spec)
            elif isinstance(spec, DjangoMiddlewareStack):
                classes = [cls for cls in spec.middleware_classes if not _middleware_names(cls) & skip]
                if len(classes) == len(spec.middleware_classes):
                    kept.append(spec)
                elif classes:
                    kept.append(DjangoMiddlewareStack(classes))
            elif not skip_all:
                if isinstance(spec, FunctionMiddlewareSpec):
                    target = spec.func
                elif isinstance(spec, type):
                    target = spec
                else:
                    target = type(spec)
                if not _middleware_names(target) & skip:
                    kept.append(spec)
        # The same list tells the caller that the route skips none of these middleware.
        if len(kept) == len(middleware_specs) and all(a is b for a, b in zip(kept, middleware_specs, strict=True)):
            return middleware_specs
        return kept

    @staticmethod
    def _clone_wrapper_middleware_spec(middleware_spec: Any) -> Any:
        """Clone supported middleware wrapper instances for per-route chains."""
        clone = getattr(middleware_spec, "clone", None)
        if callable(clone):
            return clone()

        # DjangoMiddleware wrapper
        if hasattr(middleware_spec, "middleware_class") and hasattr(middleware_spec, "init_kwargs"):
            return middleware_spec.__class__(middleware_spec.middleware_class, **middleware_spec.init_kwargs)

        # DjangoMiddlewareStack wrapper
        if hasattr(middleware_spec, "middleware_classes"):
            return middleware_spec.__class__(list(middleware_spec.middleware_classes))

        raise TypeError(
            f"Unsupported middleware wrapper instance '{type(middleware_spec).__name__}'. "
            "Pass a middleware class or supported DjangoMiddleware/DjangoMiddlewareStack wrapper."
        )

    def _wrap_middleware_spec(
        self,
        middleware_spec: Any,
        get_response: Callable[[Any], Any],
        *,
        clone_wrapper: bool = False,
    ) -> Callable[[Any], Any]:
        """Wrap a get_response callable with a normalized middleware spec."""
        if isinstance(middleware_spec, FunctionMiddlewareSpec):

            async def function_middleware(request):
                result = middleware_spec.func(request, get_response)
                if inspect.isawaitable(result):
                    return await result
                return result

            return function_middleware

        if hasattr(middleware_spec, "_create_middleware_instance"):
            wrapper_instance = (
                self._clone_wrapper_middleware_spec(middleware_spec) if clone_wrapper else middleware_spec
            )
            wrapper_instance._create_middleware_instance(get_response)
            return wrapper_instance

        if isinstance(middleware_spec, type):
            return middleware_spec(get_response)

        raise TypeError(
            f"Unsupported middleware entry '{middleware_spec!r}'. "
            "Expected middleware class, middleware wrapper, or function middleware spec."
        )

    def _build_middleware_chain(self, middleware_specs: Sequence[Any], *, clone_wrapper: bool = False) -> Callable:
        """
        Build a chain of the global middleware of an API.

        Args:
            middleware_specs: The global middleware specs of the API, or of one route
            clone_wrapper: Give the chain its own wrapper instances. A route chain
                must not share them with the chain of the API.

        Returns:
            The outermost middleware callable.
        """

        # Route executors are request-scoped and injected via request.state.
        async def inner_handler(req):
            route_executor = req.state["_bolt_route_executor"]
            return await route_executor(req)

        chain = inner_handler
        for middleware_spec in reversed(middleware_specs):
            if not self._is_python_middleware_spec(middleware_spec):
                continue
            chain = self._wrap_middleware_spec(middleware_spec, chain, clone_wrapper=clone_wrapper)

        return chain

    def _get_route_global_chain(self, middleware_specs: tuple[Any, ...]) -> Callable:
        """Get or build the global middleware chain of a route that skips global middleware.

        ``middleware_specs`` is the tuple in the metadata of the route. The route
        keeps it, so its id is stable and unique to the route. The cache is on
        the API that serves the request, so a mounted API keeps no reference to
        the APIs that mount it.
        """
        key = id(middleware_specs)
        # Double-checked lock: the first lookup only skips the lock. The second
        # lookup matters only when two threads build the same chain at once.
        chain = self._route_global_chain_cache.get(key)  # pragma: no mutate
        if chain is not None:
            return chain

        with self._route_executor_lock:
            chain = self._route_global_chain_cache.get(key)  # pragma: no mutate
            if chain is None:
                chain = self._build_middleware_chain(middleware_specs, clone_wrapper=True)
                self._route_global_chain_cache[key] = chain

        return chain

    async def _execute_handler_as_middleware_response(
        self,
        handler: Callable,
        request: dict[str, Any],
        meta: dict[str, Any],
    ) -> MiddlewareResponse:
        """Execute handler using middleware semantics and return MiddlewareResponse."""
        response_tuple = await meta["_handler_executor"](handler, request)
        return MiddlewareResponse.from_tuple(response_tuple)

    def _build_route_executor(
        self,
        handler: Callable,
        meta: dict[str, Any],
    ) -> Callable[[Any], Any]:
        """Build the route executor of one route (router+route middleware + handler)."""
        # Registration normalized both lists.
        route_specs = [*meta["_router_middleware"], *meta["_route_middleware"]]

        check_session_guards = meta["_session_guard_check"]
        if check_session_guards is None:

            async def execute_handler(req):
                return await self._execute_handler_as_middleware_response(handler, req, meta)

        else:
            # The innermost layer: Django's middleware has loaded the user.
            async def execute_handler(req):
                rejection = await check_session_guards(req)
                if rejection is not None:
                    if isinstance(rejection, HTTPException):
                        # The error format of the API, as for an HTTPException of the handler.
                        if self._await_formatter is not None and not in_lane_mode():
                            return MiddlewareResponse.from_tuple(await self._error_response_on_loop(rejection, req))
                        return MiddlewareResponse.from_tuple(self._handle_http_exception(rejection, req))
                    return rejection
                return await self._execute_handler_as_middleware_response(handler, req, meta)

        if meta["_takes_rust_answer"]:
            # Rust gives the answer of a request that it rejected or that matches
            # no route as the response of the handler. The handler does not run.
            # The answer is in a read-only field, so middleware cannot remove it.
            execute_route = execute_handler

            async def execute_handler(req):
                rust_answer = req._rust_answer
                if rust_answer is not None:
                    if len(rust_answer) == 2:
                        # An answer that an async formatter must format: (wire, arguments).
                        rust_answer = await self._format_rust_answer(*rust_answer)
                    return MiddlewareResponse.from_tuple(rust_answer)
                return await execute_route(req)

        chain = execute_handler
        for middleware_spec in reversed(route_specs):
            if not self._is_python_middleware_spec(middleware_spec):
                continue
            # Route executors are cached per route, so wrapper instances must be cloned.
            chain = self._wrap_middleware_spec(middleware_spec, chain, clone_wrapper=True)

        return chain

    def _get_route_executor(
        self,
        handler: Callable,
        meta: dict[str, Any],
    ) -> Callable[[Any], Any]:
        """Get or lazily build the cached route executor of a route.

        The key is the metadata of the route, not the handler. The route keeps
        its metadata, so its id is stable and unique to the route. The cache is
        on the API that serves the request: its metadata is its own copy, so a
        mounted API keeps no reference to the APIs that mount it.
        """
        key = id(meta)
        # Double-checked lock: the first lookup only skips the lock. The second
        # lookup matters only when two threads build the same executor at once.
        cached_executor = self._route_executor_cache.get(key)  # pragma: no mutate
        if cached_executor is not None:
            return cached_executor

        with self._route_executor_lock:
            cached_executor = self._route_executor_cache.get(key)  # pragma: no mutate
            if cached_executor is None:
                # Django middleware calls this for an exception of the handler.
                meta["_chain_error_response"] = functools.partial(self._chain_error_response, handler, meta)
                # An async Django middleware awaits this one. None means that no formatter needs an await.
                meta["_chain_error_response_on_loop"] = (
                    functools.partial(self._chain_error_response_on_loop, handler, meta)
                    if self._await_formatter is not None
                    else None
                )
                cached_executor = self._build_route_executor(handler, meta)
                self._route_executor_cache[key] = cached_executor

        return cached_executor

    def _no_route_handler(self) -> tuple[int, Callable]:
        """Return ``(handler_id, handler)`` of the route for a request that matches no route.

        Rust answers such a request with a 404 or a 405. The metadata of this
        route has the access-log filter of the API. When the API has Python
        middleware, Rust sends the answer through the middleware of the API, as
        Django runs each middleware for a 404.
        """
        if self._no_route is None:
            handler_id = self._next_handler_id
            self._route_decorator(
                "GET", _NO_ROUTE_PATH, auth=[], guards=[], include_in_schema=False, _skip_prefix=True, _routable=False
            )(_no_route)
            self._no_route = (handler_id, _no_route)
        return self._no_route

    def _rust_no_route(self, script_prefix: str | None = None) -> tuple[int, Callable, Callable, Callable]:
        """Return the route for a request that matches no route, in the form of ``_core.register_routes``."""
        handler_id, handler = self._no_route_handler()
        return (
            handler_id,
            handler,
            make_bound_dispatch(self._dispatch, handler, handler_id, script_prefix),
            make_bound_dispatch(self._dispatch_sync, handler, handler_id, script_prefix),
        )

    async def _dispatch_with_middleware(
        self,
        handler: Callable,
        request: dict[str, Any],
        api: BoltAPI,
        meta: dict[str, Any],
    ) -> Response:
        """
        Execute global middleware + per-handler route executor.

        Args:
            handler: The route handler function
            request: The request dictionary
            api: The BoltAPI instance that owns this handler (may be sub-app)
            meta: Handler metadata
        """
        global_middleware = meta["_global_middleware"]
        if global_middleware is None:
            # Build global middleware chain once per API and cache it.
            if not api._middleware_chain_built:
                with api._middleware_chain_lock:
                    if not api._middleware_chain_built:
                        api._middleware_chain = self._build_middleware_chain(api._middleware)
                        api._middleware_chain_built = True
            middleware_chain = api._middleware_chain
        else:
            middleware_chain = self._get_route_global_chain(global_middleware)

        request_state = request.state

        # Django middleware reads the view for process_view from the metadata,
        # and the error response for an exception of the handler.
        request_state["_route_meta"] = meta
        request_state["_bolt_route_executor"] = self._get_route_executor(handler, meta)

        middleware_response = await middleware_chain(request)
        if isinstance(middleware_response, MiddlewareResponse):
            return middleware_response.to_tuple()
        if isinstance(middleware_response, tuple):
            return MiddlewareResponse.from_tuple(middleware_response).to_tuple()
        # A middleware answered with what a handler can return, for example a
        # response object or a dict. The serializer of the route handles it.
        return await serialize_response(middleware_response, meta)

    async def _check_revocation(
        self,
        auth_context: dict[str, Any],
        revocation_handlers: tuple[tuple[Callable, bool] | None, ...],
    ) -> None:
        """Reject the request if the authenticated token is revoked."""
        entry = revocation_handlers[auth_context["auth_backend_index"]]
        if entry is None:
            # Matched backend has no revocation (e.g., API-key auth on a
            # route where only JWT configured one).
            return
        handler, takes_claims = entry

        # When auth_context is set, Rust guarantees auth_claims is too.
        claims = auth_context["auth_claims"]
        jti = claims.get("jti")
        if not jti:
            # Without a JTI we cannot identify which token to check.
            # Rejecting is safer than silently honoring. Rust already rejects
            # such a token when its backend has revocation, so no test reaches this.
            # pragma: no mutate start
            raise HTTPException(
                status_code=401,
                detail="Token missing 'jti' claim required for revocation",
            )
            # pragma: no mutate end
        revoked = await handler(jti, claims) if takes_claims else await handler(jti)
        if revoked:
            # Rust adds the challenge of the auth backends of the route to this 401.
            raise HTTPException(status_code=401, detail="Token has been revoked")

    async def _websocket_token_revoked(
        self,
        revocation_handlers: tuple[tuple[Callable, bool] | None, ...],
        auth_context: dict[str, Any],
    ) -> bool:
        """Whether the token of a WebSocket handshake is revoked.

        Rust awaits this before the upgrade, with the auth context of the
        handshake. A token with no ``jti`` counts as revoked, as on HTTP routes.
        """
        try:
            await self._check_revocation(auth_context, revocation_handlers)
        except HTTPException:
            return True
        return False

    async def _dispatch(self, handler: Callable, request: dict[str, Any], handler_id: int = None) -> Response:
        """
        Optimized async dispatch that calls the handler and returns response tuple.

        Performance optimizations:
        - Unchecked metadata access (guaranteed to exist)
        - Inline user loading (eliminates function call overhead)
        - Pre-compiled argument injector (zero parameter binding overhead)
        - Streamlined execution flow (minimal branching)
        - Eliminated hasattr() checks via __init__ initialization
        - Zero logging overhead: access logging moved to Rust (Granian pattern),
          only exception logging remains here (BlackSheep pattern)

        Args:
            handler: The route handler function
            request: The request dictionary
            handler_id: Handler ID to lookup original API (for merged APIs)
        """
        try:
            # 1. Direct metadata access using handler_id (int key is faster than callable key)
            # Integer hashing is O(1) with minimal overhead vs callable hashing
            meta = self._handler_meta[handler_id]

            # 2. Lazy user loading (Django pattern)
            # User is only loaded from DB when request.user is actually accessed
            # Leave the user unset when there is none. PyRequest.user then gives AnonymousUser.
            if meta["_has_auth_backends"] and (auth_context := request.get("auth")):
                revocation_handlers = meta["_revocation_handlers"]
                if revocation_handlers is not None:
                    await self._check_revocation(auth_context, revocation_handlers)

                user_id = auth_context.get("user_id")
                if user_id:
                    # Route-local loaders of the backend that authenticated.
                    # Loaders of None mean the backend has no user
                    # resolution — leave request.user unset (PyRequest
                    # getter gives AnonymousUser). The sync loader looks at the
                    # thread that forces the user. ``await request.auser()``
                    # uses the async loader.
                    loaders = meta["_user_loaders"][auth_context["auth_backend_index"]]
                    if loaders is not None:
                        request["user"] = LazyUser(loaders, user_id, auth_context)

            # 3. Middleware runs for the global Python middleware of the API that
            # registered the route, and for its router and route Python middleware.
            # A merged API keeps the middleware chain of that API (Litestar-style).
            middleware_api = meta["_middleware_api"]
            if middleware_api is not None:
                return await self._dispatch_with_middleware(handler, request, middleware_api, meta)
            # Fast path: no middleware, execute pre-compiled handler executor directly.
            return await meta["_handler_executor"](handler, request)

        except HTTPException as he:
            # An async formatter that can suspend is awaited here. On a lane,
            # no event loop runs, and the sync call of the formatter waits.
            if self._await_formatter is not None and not in_lane_mode():
                return await self._error_response_on_loop(he, request)
            return self._handle_http_exception(he, request)
        except _ErrorResponseFailure as failure:
            raise failure.error from None
        except Exception as e:
            if isinstance(e, LaneAffinityError):
                self._describe_lane_affinity_error(e, handler, handler_id)
            # A handler that ran the ORM inline on this thread may have left
            # a dead connection behind; drop it so the next request reconnects.
            _drop_broken_connections_after_error()
            if self._await_formatter is not None and not in_lane_mode():
                self._record_server_exception(e, request)
                return await self._error_response_on_loop(e, request)
            return self._handle_generic_exception(e, request=request)
        finally:
            # Auto-cleanup UploadFiles to prevent resource leaks
            # Only runs for handlers with file uploads (optimization: skip for 95%+ of requests)
            if meta["has_file_uploads"]:
                upload_files = request.state.get("_upload_files", [])
                for upload in upload_files:
                    # The close of a read file does not raise. The guard keeps the
                    # response if a file that the handler wrote fails to flush.
                    with suppress(Exception):  # pragma: no mutate
                        upload.close_sync()

    def _dispatch_sync(self, handler: Callable, request: dict[str, Any], handler_id: int = None) -> Response:
        """
        Synchronous dispatch for sync handlers without middleware/signals.

        Called directly from Rust via dispatch_sync.call1() - no coroutine creation,
        no into_future_with_locals, no asyncio event loop polling. This eliminates
        ~6-12us of async bridge overhead per request.

        Zero logging overhead: access logging (timing, method/path/status) is handled
        in Rust via const generic (compiler-eliminated when off). Only unhandled
        exception logging remains here (BlackSheep pattern — rare path only).

        Prerequisites (checked at registration time, stored in can_sync_dispatch flag):
        - Handler has a _sync_executor (sync, non-blocking, simple params)
        - No Python middleware (global or route-level)
        - No Django middleware
        - No signals

        A route with can_lane_dispatch also comes here, on a request lane. It
        has Django middleware, and the lane runs the full ``_dispatch`` flow.
        """
        meta = self._handler_meta[handler_id]
        if meta["can_lane_dispatch"]:
            return run_on_request_lane(self._dispatch, handler, request, handler_id)

        # One thread-local read for each request. The flags are plain attributes.
        connection_flags = _thread_state.connections
        try:
            # A thread that opened a connection can hold one that another thread
            # found dead, or one that CONN_MAX_AGE or CONN_HEALTH_CHECKS must check.
            if connection_flags.opened:
                check_connections_before_sync_dispatch()

            # Lazy user loading: only set when auth context has a user_id.
            # Leave the user unset when there is none. PyRequest.user then gives AnonymousUser.
            if meta["_has_auth_backends"] and (auth_context := request.get("auth")):
                user_id = auth_context.get("user_id")
                if user_id:
                    loaders = meta["_user_loaders"][auth_context["auth_backend_index"]]
                    if loaders is not None:
                        request["user"] = LazyUser(loaders, user_id, auth_context)

            # Call pre-compiled sync executor directly (no coroutine, no await)
            return meta["_sync_executor"](handler, request)

        except HTTPException as he:
            # This thread cannot wait for an async formatter that can suspend.
            # Rust runs the returned call on the worker loop, as for a QuerySet.
            if self._await_formatter is not None:
                return self._defer_error_response(he, request, meta)
            return self._handle_http_exception(he, request)
        except Exception as e:
            # A handler that ran the ORM inline on this thread may have left
            # a dead connection behind; drop it so the next request reconnects.
            _drop_broken_connections_after_error()
            if self._await_formatter is not None:
                self._record_server_exception(e, request)
                return self._defer_error_response(e, request, meta)
            return self._handle_generic_exception(e, request=request)
        finally:
            # A handler that ran the ORM inline on this thread holds a pooled
            # connection. An idle worker thread must not keep a pool slot.
            if connection_flags.holds_pooled:
                release_pooled_connections_after_sync_dispatch()
            if meta["has_file_uploads"]:
                upload_files = request.state.get("_upload_files", [])
                for upload in upload_files:
                    # The close of a read file does not raise. The guard keeps the
                    # response if a file that the handler wrote fails to flush.
                    with suppress(Exception):  # pragma: no mutate
                        upload.close_sync()

    async def _serialize_on_orm_pool(self, result: QuerySet, meta: dict[str, Any], request: dict[str, Any]) -> Response:
        """Load the rows of a QuerySet from a sync executor on the ORM pool, then serialize them.

        Rust calls this on the worker loop when a sync executor returns it. Errors
        become responses, as in ``_dispatch``.
        """
        try:
            return await serialize_queryset(result, meta)
        except HTTPException as he:
            if self._await_formatter is not None:
                return await self._error_response_on_loop(he, request)
            return self._handle_http_exception(he, request)
        except Exception as e:
            if self._await_formatter is not None:
                self._record_server_exception(e, request)
                return await self._error_response_on_loop(e, request)
            return self._handle_generic_exception(e, request=request)

    def _register_openapi_routes(self, *, middleware: list[Any] | None = None) -> None:
        """Register OpenAPI documentation routes.

        Delegates to OpenAPIRouteRegistrar for cleaner separation of concerns.
        """

        registrar = OpenAPIRouteRegistrar(self, middleware=middleware)
        registrar.register_routes()

    def _register_admin_routes(self) -> None:
        """Register Django admin as an ASGI mount."""

        registrar = AdminRouteRegistrar(self)
        registrar.register_routes()

    def native_route(self, method: str, path: str, capsule: Any) -> None:
        """Serve ``method path`` with a Rust handler from another extension module.

        ``capsule`` is a ``django_bolt.native_handler.v1`` PyCapsule; the
        ``bolt-native-abi`` crate defines its contract. The route matches as a
        Python route does. The request does not go into Python, so Python
        middleware, authentication, guards, rate limits, dependency injection
        and the access log do not run. Global CORS and compression apply. A
        native route with the method and path of another route stops startup.
        A path parameter type other than ``path`` raises ``ValueError``,
        because Bolt does not check it for a native route.
        """
        method = method.upper()
        if method not in _HTTP_METHODS:
            raise ValueError(f"Unsupported HTTP method for a native route: {method}")
        path = _leading_slash(path) or "/"
        full_path = _normalize_path(f"{self.prefix}{path}" if self.prefix else path, self.trailing_slash)
        _refuse_typed_native_path_params(full_path)
        _refuse_repeated_path_params(full_path)
        # Check the capsule now, so a bad capsule stops startup before runbolt
        # starts its worker processes.
        _core.check_native_capsule(capsule)
        self._native_routes.append((method, full_path, capsule))

    @property
    def urls(self) -> tuple[ApiURLConf, str | None, str | None]:
        """Mount this API in Django's URLconf, as ``admin.site.urls`` does.

        Usage::

            urlpatterns = [path("missions/", api.urls)]

        Bolt then serves each route of this API under ``missions/``, and
        ``reverse()`` gives the same path. The ``namespace`` of this API is the
        app and the instance namespace. An enclosing ``include()`` adds its own
        namespace in front of it.
        """
        return ApiURLConf(self), self.namespace, self.namespace

    def mount(self, path: str, app: BoltAPI) -> None:
        """
        Mount a sub-application at a given path (FastAPI-style).

        The mounted app's routes are copied to this app with the path prefix prepended.
        The ``prefix`` of this app comes before the mount path.
        Each sub-app maintains its own middleware, auth, and configuration.
        The lifespan of the mounted app runs with this app. It starts after
        the lifespan of this app, and it stops before it.

        Usage:
            # Create a sub-application with its own middleware
            middleware_app = BoltAPI(
                middleware=[RequestIdMiddleware, TenantMiddleware],
                django_middleware=True,
            )

            @middleware_app.get("/demo")
            async def demo_endpoint(request: Request):
                return {"status": "ok"}

            # Mount it at /middleware
            api = BoltAPI()
            api.mount("/middleware", middleware_app)

            # Results in: GET /middleware/demo

        Args:
            path: URL prefix for all routes in the sub-app (e.g., "/api/v2")
            app: BoltAPI instance to mount

        Raises:
            ValueError: ``app`` is this API, or ``app`` already has the routes
                of this API. Also when a handler of ``app`` takes a parameter
                of ``path`` as an argument: a mounted route reads such a
                parameter from ``request.params``.

        Note:
            Unlike include_router(), mount() preserves the sub-app's middleware
            and configuration independently. This is similar to FastAPI's mount()
            for sub-applications.
        """
        if not isinstance(app, BoltAPI):
            raise TypeError(
                f"mount() expects a BoltAPI instance, got {type(app).__name__}. "
                f"Use include_router() for Router instances."
            )
        # mount() copies the routes of ``app``. For this API, the copy never ends.
        if app is self:
            raise ValueError("An API cannot mount itself.")
        if any(owner is self for owner in app._handler_api_map.values()):
            raise ValueError("The mounted API already has the routes of this API (a mount cycle).")
        _refuse_mount_path_arguments(path, app)

        # The server has one error formatter, as in ``runbolt``. This API takes the
        # formatter of the mounted API, and two different formatters are an error.
        child_formatter = app._error_formatter
        if child_formatter is not None and self._error_formatter not in (None, child_formatter):
            raise ValueError(
                "The mounted API sets a different error_formatter. Set the same error_formatter on both APIs, or on one."
            )

        # The prefix of this API applies to the mounted endpoints, as to each
        # route, native route and ASGI mount of this API.
        if self.prefix:
            path = f"{self.prefix}/{path.strip('/')}"

        # Normalize path prefix: ensure leading slash, strip trailing slash.
        # A path of only slashes is the root, as an empty path is.
        stripped_path = path.strip("/")
        mount_path = "/" + stripped_path if stripped_path else ""

        self._mount(app, mount_path, lambda route_path: _normalize_path(mount_path + route_path, self.trailing_slash))

    def _mount(self, app: BoltAPI, mount_path: str, join: Callable[[str], str]) -> None:
        """Copy each endpoint of ``app`` into this API, as ``mount()`` does.

        ``mount_path`` is the path under which ``app`` serves: a leading slash,
        and no trailing slash. ``join`` gives the path of a route or a native
        route of ``app``. The other endpoints join ``mount_path`` and their own path.
        """
        child_formatter = app._error_formatter

        # Prepare MCP definitions before mutating the parent. A mounted child
        # is removed from global discovery below, so its MCP endpoints must be
        # copied just like its HTTP, WebSocket, and ASGI endpoints.
        child_mcp_mounts: list[dict[str, Any]] = []
        existing_mcp_paths = {definition["path"] for definition in self._mcp_mounts}
        for definition in app._mcp_mounts:
            if definition.get("verify_token") is not None:
                raise ValueError(
                    "Cannot mount a child BoltAPI containing an OAuth-protected MCP server. "
                    "Mount it directly at its final path so its OAuth audience and resource metadata remain valid."
                )
            child_definition = definition.copy()
            child_path = definition["path"]
            child_definition["path"] = _normalize_mount_prefix(mount_path + child_path)
            if child_definition["path"] in existing_mcp_paths:
                raise ValueError(f"An MCP server is already mounted at {child_definition['path']!r} on this API")
            existing_mcp_paths.add(child_definition["path"])
            child_mcp_mounts.append(child_definition)

        # Check each combined path before this API changes.
        mounted_paths = [route_path for _method, route_path, *_rest in app._routes + app._native_routes]
        mounted_paths.extend(ws_path for ws_path, _handler_id, _handler in app._websocket_routes)
        for mounted_path in mounted_paths:
            _refuse_repeated_path_params(join(mounted_path))

        # Copy routes from sub-app to this app with path prefix
        for method, route_path, handler_id, handler in app._routes:
            new_path = join(route_path)

            # Create new handler ID in parent's namespace
            new_handler_id = self._next_handler_id
            self._next_handler_id += 1

            # Register route in parent
            self._routes.append((method, new_path, new_handler_id, handler))

            # Copy handler metadata (now keyed by handler_id for performance)
            if handler_id in app._handler_meta:
                # A route that inherits takes the mounted API's value here, so
                # the next outer layer sees it as decided (Litestar layering).
                meta = app._handler_meta[handler_id]
                self._handler_meta[new_handler_id] = {
                    **meta,
                    "include_in_schema": _layer(meta["include_in_schema"], app.include_in_schema),
                    "mount_namespaces": (app.namespace or "", *meta.get("mount_namespaces", ())),
                }

                if self._emit_signals:
                    self._handler_meta[new_handler_id]["can_lane_dispatch"] = False

            # Copy middleware metadata (with path updated)
            if handler_id in app._handler_middleware:
                middleware_meta = app._handler_middleware[handler_id].copy()
                middleware_meta["path"] = new_path
                if self._emit_signals:
                    # The parent dispatches the route. Its signals need the async path and both request maps.
                    middleware_meta["can_sync_dispatch"] = False
                    middleware_meta["can_lane_dispatch"] = False
                    middleware_meta["needs_query"] = True
                    middleware_meta["needs_headers"] = True
                    middleware_meta.pop("prebind_only", None)
                self._handler_middleware[new_handler_id] = middleware_meta

            # A route that ``app`` mounted from another API keeps that API.
            self._handler_api_map[new_handler_id] = app._handler_api_map.get(handler_id, app)

        for method, route_path, capsule in app._native_routes:
            new_path = join(route_path)
            _refuse_typed_native_path_params(new_path)
            self._native_routes.append((method, new_path, capsule))

        # Copy WebSocket routes
        for ws_path, handler_id, handler in app._websocket_routes:
            # A WebSocket route path has no trailing slash: see _websocket_decorator.
            new_path = _normalize_path(join(ws_path), "strip")

            new_handler_id = self._next_handler_id
            self._next_handler_id += 1

            self._websocket_routes.append((new_path, new_handler_id, handler))

            # Copy handler metadata, layered as for HTTP routes above.
            if handler_id in app._handler_meta:
                meta = app._handler_meta[handler_id]
                self._handler_meta[new_handler_id] = {
                    **meta,
                    "include_in_schema": _layer(meta["include_in_schema"], app.include_in_schema),
                    "mount_namespaces": (app.namespace or "", *meta.get("mount_namespaces", ())),
                }

            if handler_id in app._handler_middleware:
                middleware_meta = app._handler_middleware[handler_id].copy()
                middleware_meta["path"] = new_path
                self._handler_middleware[new_handler_id] = middleware_meta

            # A route that ``app`` mounted from another API keeps that API.
            self._handler_api_map[new_handler_id] = app._handler_api_map.get(handler_id, app)

        for asgi_prefix, asgi_app in app._asgi_mounts:
            if mount_path:
                if asgi_prefix == "/":
                    new_asgi_prefix = _normalize_mount_prefix(mount_path)
                else:
                    new_asgi_prefix = _normalize_mount_prefix(mount_path + asgi_prefix)
            else:
                new_asgi_prefix = asgi_prefix

            if new_asgi_prefix in self._asgi_mount_prefixes:
                raise ValueError(f"Duplicate ASGI mount prefix: {new_asgi_prefix}")
            self._asgi_mount_prefixes.add(new_asgi_prefix)
            self._asgi_mounts.append((new_asgi_prefix, asgi_app))

        self._mcp_mounts.extend(child_mcp_mounts)
        # A server of this API also runs the lifespans of the mounted API. An
        # API that is mounted two times still starts one time.
        for source_lifespan in app._source_lifespans:
            if source_lifespan not in self._source_lifespans:
                self._source_lifespans.append(source_lifespan)
        # Last, so that a mount that raises does not change the formatter.
        if child_formatter is not None:
            self._error_formatter = child_formatter

    def _served_at(self, prefixes: Sequence[str]) -> BoltAPI:
        """Return an API that serves the routes of this API under each URLconf prefix.

        The new API has the settings of this API, so its own routes (the docs
        routes and the route for a request that matches no route) behave as
        the routes of this API. It runs the lifespan of this API one time.
        """
        served = BoltAPI(**self._init_kwargs)
        served._compression = self._compression
        # The docs move with the API, under its first prefix.
        config = self._openapi_config
        if config is not None and prefixes[0]:
            config = dataclasses.replace(config, path="/" + prefixes[0].rstrip("/") + config.path)
        served._openapi_config = config
        for prefix in prefixes:
            if prefix and any(definition.get("verify_token") is not None for definition in self._mcp_mounts):
                raise ImproperlyConfigured(
                    f"The URLconf mounts a BoltAPI with an OAuth-protected MCP server under {prefix!r}. "
                    "The OAuth audience and resource metadata of the server name its own path. "
                    'Mount this API with path("", api.urls), or move the MCP server to an API at the root.'
                )
            mount_path = "/" + prefix.rstrip("/") if prefix else ""
            _refuse_mount_path_arguments(mount_path, self)
            served._mount(self, mount_path, functools.partial(join_mount_path, prefix))
        return served

    def mount_asgi(self, path: str, app: Callable[..., Any]) -> None:
        """Mount an ASGI app at a static prefix (evaluated after Bolt route miss)."""
        if not callable(app):
            raise TypeError(f"mount_asgi() expects a callable ASGI application, got {type(app).__name__}")

        mount_path = _normalize_mount_prefix(path)

        if self.prefix:
            if mount_path == "/":
                mount_path = _normalize_mount_prefix(self.prefix)
            else:
                mount_path = _normalize_mount_prefix(self.prefix + mount_path)

        if mount_path in self._asgi_mount_prefixes:
            raise ValueError(f"Duplicate ASGI mount prefix: {mount_path}")

        self._asgi_mount_prefixes.add(mount_path)
        self._asgi_mounts.append((mount_path, app))

    def mount_django(self, path: str, app: Any | None = None, *, clear_root_path: bool = False) -> None:
        """Mount Django's ASGI app at a path prefix (convenience wrapper over mount_asgi).

        Args:
            path: URL prefix (e.g. ``"/admin"``).
            app: ASGI callable; defaults to ``get_asgi_application()``.
            clear_root_path: Set ``root_path=""`` before Django sees the scope.
                Required when URL patterns already include the mount prefix
                (e.g. ``/admin/...``).
        """
        asgi_app = app
        if asgi_app is None:
            asgi_app = get_asgi_application()

        async def django_mount_wrapper(scope, receive, send):
            django_scope = _rewrite_scope_for_django_mount(scope)
            if clear_root_path:
                if django_scope is scope:
                    django_scope = dict(scope)
                django_scope["root_path"] = ""
            # Django's ASGIHandler takes FORCE_SCRIPT_NAME in place of root_path.
            # Then its URLs start with the script name, not with the mount path.
            root_path = "" if django_settings.FORCE_SCRIPT_NAME else django_scope.get("root_path") or ""

            async def django_send(message):
                rewritten = _rewrite_django_mount_redirect_message(message, root_path)
                await send(rewritten)

            await asgi_app(django_scope, receive, django_send)

        # Django's ASGIHandler serves HTTP only. Keep WebSocket connections off it.
        if isinstance(asgi_app, ASGIHandler):
            django_mount_wrapper._bolt_http_only = True

        self.mount_asgi(path, django_mount_wrapper)

    def mount_mcp(
        self,
        mcp: Any,
        path: str = "/mcp",
        *,
        auth: list[Any] | None = None,
        guards: list[Any] | None = None,
        oauth: Any | None = None,
        expose: Any | None = None,
        allowed_hosts: list[str] | None = None,
        allowed_origins: list[str] | None = None,
    ) -> None:
        """Serve an MCP (Model Context Protocol) server over Streamable HTTP on this API.

        Registers the MCP endpoint (POST/GET/DELETE) at ``path`` (default ``/mcp``)::

            from bolt_mcp import MCP

            mcp = MCP("my-server")
            api.mount_mcp(mcp, expose=[get_item])

        Requires the optional ``bolt-mcp`` package. ``auth``/``guards`` enforce
        django-bolt auth in Rust before the handler; ``oauth`` enables the OAuth 2.1
        Resource Server flow; ``expose`` is an explicit allowlist of existing route
        handlers to surface as tools. See :func:`bolt_mcp.mount_mcp` for details.
        """
        # Lazy import keeps bolt-mcp an optional dependency: django-bolt core never
        # imports it at module load, only when mount_mcp is actually called.
        try:
            from bolt_mcp import mount_mcp  # noqa: PLC0415
        except ImportError as exc:
            raise ImportError(
                "api.mount_mcp(...) requires the optional 'bolt-mcp' package. Install it with `pip install 'django-bolt[mcp]'`."
            ) from exc
        mount_mcp(
            self,
            mcp,
            path,
            auth=auth,
            guards=guards,
            oauth=oauth,
            expose=expose,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )

    def include_router(self, router: Router, prefix: str = "") -> None:
        """
        Include a Router's routes into this API.

        This method copies all routes from the router to this API, applying
        the optional prefix. Router-level middleware, auth, and guards are
        merged with route-specific settings.

        Usage:
            from django_bolt import BoltAPI, Router

            users_router = Router(prefix="/users", tags=["users"])

            @users_router.get("")
            async def list_users():
                return []

            @users_router.get("/{user_id}")
            async def get_user(user_id: int):
                return {"id": user_id}

            api = BoltAPI()
            api.include_router(users_router)
            # Results in: GET /users, GET /users/{user_id}

            # With additional prefix
            api.include_router(users_router, prefix="/api/v1")
            # Results in: GET /api/v1/users, GET /api/v1/users/{user_id}

        A router with a parent (`Router(parent=...)` or `Router.include_router`)
        registers one time for each `prefix`, with the prefixes of its parents.
        A call with the router and a call with its parent give the same route.

        Args:
            router: Router instance containing routes to include
            prefix: Additional URL prefix to prepend (combined with router's prefix)
        """
        if not isinstance(router, Router):
            raise TypeError(
                f"include_router() expects a Router instance, got {type(router).__name__}. "
                f"Use mount() for BoltAPI sub-applications."
            )

        # A router with a parent registers one time for each prefix, with the
        # prefixes of its parents. It is the same route if this call includes
        # the router or its parent, and the order of the calls has no effect.
        prefix = prefix.rstrip("/")
        included = self._included_child_routers.setdefault(prefix, set())
        if router in included:
            return

        # Get all routes from router (including nested routers)
        all_routes = router.get_all_routes(skip=included)
        included.update(router.child_routers())
        if router._parent is not None:
            included.add(router)
            prefix += router.parent_prefix()

        for method, route_path, handler, meta in all_routes:
            route_meta = dict(meta)

            # Compute full path with optional prefix
            full_path = prefix + route_path

            # Extract route-specific overrides from meta
            route_auth = route_meta.pop("auth", None)
            route_guards = route_meta.pop("guards", None)
            route_tags = route_meta.pop("tags", None)
            route_router_middleware = route_meta.pop("_router_middleware", [])

            # The API makes the routes of a class view, with the full path.
            if method in (CLASS_VIEW, CLASS_VIEWSET):
                register = self.view if method == CLASS_VIEW else self.viewset
                register(
                    full_path,
                    **route_meta["_class_options"],
                    _router_defaults={
                        "auth": route_auth,
                        "guards": route_guards,
                        "tags": route_tags,
                        "middleware": route_router_middleware,
                    },
                )(handler)
                continue

            # Register route with merged settings and preserved router middleware.
            if method.upper() not in _HTTP_METHODS:
                continue

            decorator = self._route_decorator(
                method.upper(),
                full_path,
                auth=route_auth,
                guards=route_guards,
                tags=route_tags,
                _router_middleware=route_router_middleware,
                **route_meta,
            )

            # Apply decorator to register handler
            decorator(handler)

    @property
    def _has_lifespan(self) -> bool:
        """Check if this API, or an API that it mounts, has a lifespan context manager."""
        return bool(self._source_lifespans)
