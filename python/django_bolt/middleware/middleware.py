"""
Middleware system for Django-Bolt.

Provides both decorator-based and class-based middleware approaches.
Middleware can be applied globally to all routes or selectively to specific routes.

Performance is the utmost priority - the middleware system is designed for zero overhead:
- Hot-path operations (CORS, rate limiting, JWT validation) run in Rust
- Python middleware only runs when explicitly configured
- Lazy evaluation and minimal allocations
- Pattern matching compiled once at startup
"""

from __future__ import annotations

import inspect
import logging
import re
import time
import traceback
import uuid
import warnings
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from re import Pattern
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    Union,
    runtime_checkable,
)

import msgspec

from ..exceptions import HTTPException, ValidationException

if TYPE_CHECKING:
    from ..request import Request
    from ..responses import Response


# ═══════════════════════════════════════════════════════════════════════════
# Type Aliases
# ═══════════════════════════════════════════════════════════════════════════


# Type alias for get_response function (Django-style)
GetResponse = Callable[["Request"], Awaitable["Response"]]


# Type alias for middleware class (Django-style: takes get_response in __init__)
MiddlewareType = Union[
    "MiddlewareProtocol",
    type["BaseMiddleware"],
]


@dataclass(frozen=True, slots=True)
class FunctionMiddlewareSpec:
    """Marker for function-style middleware attached to route handlers."""

    func: Callable


def mark_route_handler(handler: Callable) -> None:
    """Record that a route decorator of an API read the configuration of a handler.

    The mark is a list of the config decorators that ran after the last route
    decorator. `functools.wraps` copies the reference, so a wrapper shares the
    list of its function.
    """
    unread = getattr(handler, "__bolt_unread_config__", None)
    if unread is not None:
        unread.clear()
        return
    try:
        handler.__bolt_unread_config__ = []
    except AttributeError:
        # A bound method takes no attribute, so it takes no config decorator either.
        return


def note_config_decorator(handler: Callable, decorator: str) -> None:
    """Record a config decorator that ran after a route decorator registered the handler.

    The next route decorator reads the configuration and clears the record. A
    record that stays is a decorator above the route decorator, which has no
    effect. `refuse_unread_route_config` raises for it at startup.
    """
    unread = getattr(handler, "__bolt_unread_config__", None)
    if unread is not None:
        unread.append(decorator)


def refuse_unread_route_config(
    routes: Iterable[tuple[str, str, int, Callable]], websocket_routes: Iterable[tuple[str, int, Callable]]
) -> None:
    """Raise TypeError for a config decorator that is above the route decorator of a route.

    The arguments are the `_routes` and the `_websocket_routes` of the API that starts.
    """
    handlers = [(f"{method} {path}", handler) for method, path, _handler_id, handler in routes]
    handlers.extend((f"WEBSOCKET {path}", handler) for path, _handler_id, handler in websocket_routes)
    for route, handler in handlers:
        unread = getattr(handler, "__bolt_unread_config__", None)
        if unread:
            raise TypeError(
                f"@{unread[0]} is above the route decorator of {route}, so it has no effect. "
                "Put it below the route decorator: the route decorator reads the configuration of the handler "
                "when it registers the route."
            )


def _ensure_handler_middleware_list(handler: Callable) -> list[Any]:
    """Get/create per-handler middleware metadata list."""
    if not hasattr(handler, "__bolt_middleware__"):
        handler.__bolt_middleware__ = []
    return handler.__bolt_middleware__


def _is_function_middleware_callable(spec: Any) -> bool:
    """Return True only for plain function-style middleware callables."""
    return inspect.isfunction(spec) or inspect.ismethod(spec) or inspect.isbuiltin(spec)


# The dict types that Rust reads (crates/bolt-core/src/metadata.rs). Nothing reads another dict.
_DICT_MIDDLEWARE_TYPES = ("cors", "rate_limit")
_DICT_MIDDLEWARE_HINT = 'The known types are "cors" (as @cors(...)) and "rate_limit" (as @rate_limit(...)).'

# The keys that Rust reads from a dict of each type. They are the keyword arguments of the decorator.
_DICT_MIDDLEWARE_KEYS = {
    "cors": ("type", "origins", "origin_regexes", "methods", "headers", "expose_headers", "credentials", "max_age"),
    "rate_limit": ("type", "rps", "burst", "key", "authenticated"),
}

# The decorator that does what a keyword argument of @middleware seems to ask for.
_MIDDLEWARE_KEYWORD_DECORATORS = {
    "cors": "@cors(...)",
    "skip": "@skip_middleware(...)",
    "rate_limit": "@rate_limit(...)",
}


def _check_dict_middleware(spec: dict[str, Any], context: str) -> None:
    """Raise for a dict config that no middleware reads, or that its decorator refuses.

    The dict gets the checks of @cors or @rate_limit. The dict itself does not
    change: Rust reads it. A None value is a missing value, as in Rust. A key
    that Rust does not read raises TypeError, as an unknown keyword argument
    of the decorator does.
    """
    if "type" not in spec:
        raise ValueError(f"{context} middleware dict has no 'type'. {_DICT_MIDDLEWARE_HINT}")
    if spec["type"] not in _DICT_MIDDLEWARE_TYPES:
        raise ValueError(f"{context} middleware dict has the unknown type {spec['type']!r}. {_DICT_MIDDLEWARE_HINT}")

    # The config of a route is its complete allow list, so it needs an origin.
    # The config of an API or a router can keep the allow list of the outer config.
    on_route = context == "route"
    where = f"@middleware(type='{spec['type']}')" if on_route else f"{context} {spec['type']} dict"
    # Nothing reads a key with another name, so the option that its author meant would not apply.
    known = _DICT_MIDDLEWARE_KEYS[spec["type"]]
    for name in spec:
        if name not in known:
            valid = ", ".join(repr(key) for key in known[:-1])
            raise TypeError(f"{where} has the unknown key {name!r}. The valid keys are {valid} and {known[-1]!r}.")

    options = {name: value for name, value in spec.items() if value is not None}
    if spec["type"] == "rate_limit":
        _checked_rate_limit_config(
            options.get("rps", 100), options.get("burst"), options.get("key", "ip"), options.get("authenticated")
        )
        return
    _checked_cors_config(
        where,
        origins=options.get("origins"),
        origin_regexes=options.get("origin_regexes"),
        methods=options.get("methods"),
        headers=options.get("headers"),
        expose_headers=options.get("expose_headers"),
        credentials=options.get("credentials", False),
        max_age=options.get("max_age", 3600),
        require_origins=on_route,
    )


def normalize_middleware_specs(
    middleware_specs: list[Any] | tuple[Any, ...] | None,
    *,
    context: str,
    allow_function_middleware: bool = False,
) -> list[Any]:
    """
    Normalize and validate middleware specs.

    Allowed forms:
    - Middleware classes (Django-style __init__(get_response), with callable instances)
    - DjangoMiddleware / DjangoMiddlewareStack wrapper instances
    - Dict middleware metadata (Rust-handled middleware) with the type "cors" or "rate_limit"
    - FunctionMiddlewareSpec (route-level only)
    - Raw middleware functions (route-level only; converted to FunctionMiddlewareSpec)

    Raises:
        TypeError: An entry is of another kind, or a dict holds a value of the wrong type.
        ValueError: A dict has no "type", or a type that is not "cors" or "rate_limit",
            or a value that @cors or @rate_limit refuses.
    """
    normalized: list[Any] = []
    if not middleware_specs:
        return normalized

    for spec in middleware_specs:
        if isinstance(spec, dict):
            _check_dict_middleware(spec, context)
            normalized.append(spec)
            continue

        if isinstance(spec, FunctionMiddlewareSpec):
            if not allow_function_middleware:
                raise TypeError(
                    f"{context} middleware does not support function-style middleware. "
                    "Use middleware classes or DjangoMiddleware/DjangoMiddlewareStack wrappers."
                )
            normalized.append(spec)
            continue

        # Fail-fast for plain middleware instances.
        if isinstance(spec, (BaseMiddleware, Middleware)):
            raise TypeError(
                f"{context} middleware does not accept middleware instances ({type(spec).__name__}). "
                "Pass middleware classes instead, e.g. middleware=[MyMiddleware]."
            )

        # Django middleware wrappers are instance-based by design.
        if hasattr(spec, "_create_middleware_instance"):
            normalized.append(spec)
            continue

        if isinstance(spec, type):
            # The chain calls the instance with the request. `type` gives each
            # class a __call__ that builds an instance, so read the classes.
            if not any("__call__" in vars(base) for base in spec.__mro__ if base is not object):
                raise TypeError(
                    f"{context} middleware class {spec.__name__} has no __call__. "
                    "A middleware class takes get_response in __init__, and Bolt calls its instance with the request."
                )
            normalized.append(spec)
            continue

        if callable(spec):
            if allow_function_middleware and _is_function_middleware_callable(spec):
                normalized.append(FunctionMiddlewareSpec(spec))
                continue
            raise TypeError(
                f"{context} middleware does not accept middleware instances ({type(spec).__name__}). "
                "Pass middleware classes instead, e.g. middleware=[MyMiddleware]."
            )

        raise TypeError(
            f"Unsupported {context} middleware entry: {spec!r}. "
            "Expected middleware class, DjangoMiddleware wrapper, dict config, or function middleware (route-level only)."
        )

    return normalized


# ═══════════════════════════════════════════════════════════════════════════
# Middleware Protocol
# ═══════════════════════════════════════════════════════════════════════════


@runtime_checkable
class MiddlewareProtocol(Protocol):
    """
    Protocol for Django-Bolt middleware (Django-style pattern).

    Uses the same pattern as Django middleware:
    - __init__(get_response): Receives the next middleware/handler in chain
    - __call__(request): Processes the request

    This unified pattern works for both Django and Bolt middleware.

    Example:
        class TimingMiddleware:
            def __init__(self, get_response):
                self.get_response = get_response

            async def __call__(self, request: Request) -> Response:
                start = time.time()
                request.state["start_time"] = start

                response = await self.get_response(request)

                elapsed = time.time() - start
                response.headers["X-Response-Time"] = f"{elapsed:.3f}s"
                return response

    The middleware can:
    - Modify the request before passing it on
    - Short-circuit by returning a response directly: a response object such
      as JSON, or another value that a handler can return
    - Modify the response after the handler executes
    - Add data to request.state for downstream handlers
    """

    def __init__(self, get_response: GetResponse) -> None: ...

    async def __call__(self, request: Request) -> Response: ...


# ═══════════════════════════════════════════════════════════════════════════
# Base Middleware Class
# ═══════════════════════════════════════════════════════════════════════════


class BaseMiddleware(ABC):
    """
    Base class for Django-Bolt middleware (Django-style pattern).

    Uses the same pattern as Django middleware:
    - __init__(get_response): Receives the next middleware/handler in chain
    - __call__(request): Processes the request

    Provides:
    - Path exclusion patterns (glob-style wildcards)
    - Method filtering

    Example:
        class AuthMiddleware(BaseMiddleware):
            exclude_paths = ["/health", "/metrics", "/docs/*"]
            exclude_methods = ["OPTIONS"]

            async def process_request(self, request: Request) -> Response:
                if not request.headers.get("authorization"):
                    raise HTTPException(401, "Unauthorized")
                return await self.get_response(request)

    Performance:
        - Pattern matching is compiled once at instantiation
        - Exclusion checks are O(1) for methods, O(n) regex match for paths
        - No allocations in hot path
    """

    # Paths to exclude from this middleware (supports wildcards)
    exclude_paths: list[str] | None = None

    # HTTP methods to exclude
    exclude_methods: list[str] | None = None

    # Compiled exclusion pattern (set during __init__)
    _exclude_pattern: Pattern | None = None
    _exclude_methods_set: set[str] | None = None

    def __init__(self, get_response: GetResponse) -> None:
        """
        Initialize middleware with get_response (Django-style).

        Args:
            get_response: The next middleware/handler in the chain
        """
        self.get_response = get_response

        # Compile path exclusion patterns once
        if self.exclude_paths:
            patterns = []
            for path in self.exclude_paths:
                # Convert glob patterns to regex
                pattern = re.escape(path).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
                patterns.append(f"^{pattern}$")
            self._exclude_pattern = re.compile("|".join(patterns))

        # Convert method list to set for O(1) lookup
        if self.exclude_methods:
            self._exclude_methods_set = {m.upper() for m in self.exclude_methods}

    async def __call__(self, request: Request) -> Response:
        """Process request, checking exclusions first."""
        # Check exclusions (fast path)
        if self._should_skip(request):
            return await self.get_response(request)

        return await self.process_request(request)

    def _should_skip(self, request: Request) -> bool:
        """
        Check if this request should skip the middleware.

        Performance: O(1) for method check, O(n) regex for path check.
        """
        # Check method exclusion (O(1) set lookup)
        if self._exclude_methods_set and request.method in self._exclude_methods_set:
            return True

        # Check path exclusion (regex match)
        # The patterns name route paths, so they match the path without the script name.
        return bool(self._exclude_pattern and self._exclude_pattern.match(request.path_info))

    @abstractmethod
    async def process_request(self, request: Request) -> Response:
        """
        Process the request. Override this in subclasses.

        Call self.get_response(request) to continue the chain. To answer
        without the handler, return a response object such as JSON, or another
        value that a handler can return.

        Args:
            request: The incoming request

        Returns:
            Response object
        """
        ...


# ═══════════════════════════════════════════════════════════════════════════
# Simple Middleware Class (convenience alias)
# ═══════════════════════════════════════════════════════════════════════════


class Middleware(ABC):
    """
    Simple middleware base class (Django-style pattern).

    Alias for BaseMiddleware without exclusion patterns.
    Use this for simple middleware that doesn't need path/method filtering.

    Example:
        class MyMiddleware(Middleware):
            async def process_request(self, request: Request) -> Response:
                # Do something before
                response = await self.get_response(request)
                # Do something after
                return response
    """

    def __init__(self, get_response: GetResponse) -> None:
        """Initialize with get_response (next in chain)."""
        self.get_response = get_response

    @abstractmethod
    async def process_request(self, request: Request) -> Response:
        """
        Process the request.

        Call self.get_response(request) to continue the chain. To answer
        without the handler, return a response object such as JSON, or another
        value that a handler can return.

        Args:
            request: The incoming request object

        Returns:
            Response object
        """
        pass

    async def __call__(self, request: Request) -> Response:
        """Process request through middleware."""
        return await self.process_request(request)


# ═══════════════════════════════════════════════════════════════════════════
# Middleware Decorators
# ═══════════════════════════════════════════════════════════════════════════


def middleware(*args, **kwargs):
    """
    Decorator to attach middleware to a route handler.

    Can be used as:
    - @middleware(MyMiddlewareClass, OtherMiddlewareClass)
    - @middleware on a function `(request, call_next)`, which makes a route decorator
    - @middleware(type="cors", origins=["https://example.com"]) or the same as one dict.
      The type is "cors" or "rate_limit". The config gets the checks of @cors(...) or
      @rate_limit(...).

    To skip a middleware, use @skip_middleware(...).

    Raises:
        TypeError: A keyword argument without `type`, an entry that is not a middleware,
            or a config value of the wrong type.
        ValueError: A dict or keyword config whose type is not "cors" or "rate_limit",
            or a config value that @cors or @rate_limit refuses.

    Example:
        @api.post("/upload")
        @middleware(
            ValidateContentTypeMiddleware,
            FileSizeLimitMiddleware,
        )
        async def upload_file(request: Request) -> dict:
            return {"uploaded": True}
    """
    # Keyword arguments are one dict config. Check it here, not in the
    # decorator: nothing reads a config of another form.
    if kwargs:
        if "type" not in kwargs:
            name = next(iter(kwargs))
            use = _MIDDLEWARE_KEYWORD_DECORATORS.get(name)
            hint = (
                f"Use {use}."
                if use
                else 'Give middleware classes as positional arguments. A dict config needs type="cors" or type="rate_limit".'
            )
            raise TypeError(f"@middleware() does not take the keyword argument {name!r}. {hint}")
        _check_dict_middleware(kwargs, "route")

    def attach_middleware(handler: Callable, middleware_spec: Any) -> Callable:
        note_config_decorator(handler, "middleware")
        handler_middleware = _ensure_handler_middleware_list(handler)
        handler_middleware.append(middleware_spec)
        return handler

    # @middleware used directly on a function-style middleware declaration:
    #     @middleware
    #     async def my_middleware(request, call_next): ...
    # Returns a route decorator that attaches function middleware to handlers.
    if len(args) == 1 and callable(args[0]) and not kwargs and not isinstance(args[0], (type,)):
        fn_spec = normalize_middleware_specs([args[0]], context="route", allow_function_middleware=True)[0]

        def route_decorator(handler: Callable) -> Callable:
            return attach_middleware(handler, fn_spec)

        return route_decorator

    def decorator(handler: Callable) -> Callable:
        normalized = normalize_middleware_specs(args, context="route", allow_function_middleware=True)
        for spec in normalized:
            if isinstance(spec, dict):
                _reject_second_config(handler, spec.get("type"))
            attach_middleware(handler, spec)

        # Support dict-style middleware metadata (e.g. @middleware(type="cors", ...))
        if kwargs:
            _reject_second_config(handler, kwargs.get("type"))
            attach_middleware(handler, kwargs)

        return handler

    return decorator


# The characters of a header name (RFC 9110, token).
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

# Rust keeps a rate limit count in a u32.
_U32_MAX = 2**32 - 1


def _rate_limit_count(name: str, value: Any) -> int:
    """Return a count of @rate_limit. Raise for a value that is not an int from 1 to 2**32 - 1."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"rate_limit {name} must be an int, got {type(value).__name__} {value!r}")
    if value < 1:
        raise ValueError(f"rate_limit {name} must be 1 or more, got {value}")
    if value > _U32_MAX:
        raise ValueError(f"rate_limit {name} must be at most {_U32_MAX}, got {value}")
    return value


def _checked_rate_limit_config(rps: Any, burst: Any, key: Any, authenticated: Any = None) -> dict[str, Any]:
    """Return the rate limit config that Rust reads. Raise for a bad value.

    @rate_limit and a rate_limit dict both use this check.
    """
    rps = _rate_limit_count("rps", rps)
    # Rust keeps each count in a u32, so a doubled rps saturates, as its own default does.
    burst = min(rps * 2, _U32_MAX) if burst is None else _rate_limit_count("burst", burst)
    if not isinstance(key, str):
        raise TypeError(f"rate_limit key must be a str, got {type(key).__name__} {key!r}")
    if not key:
        raise ValueError("rate_limit key must not be empty")
    # Rust reads "ip", "user" and "api_key" in any letter case. Each other key
    # is the name of a request header. No request has a header with another
    # character in its name, so each caller would share one bucket.
    if not _HEADER_NAME.fullmatch(key):
        raise ValueError(f'rate_limit key must be "ip", "user", "api_key" or the name of a request header, got {key!r}')
    config = {"type": "rate_limit", "rps": rps, "burst": burst, "key": key}
    if authenticated is not None:
        config["authenticated"] = _checked_authenticated_limit(authenticated, key, rps)
    return config


def _checked_authenticated_limit(authenticated: Any, key: str, rps: int) -> dict[str, int]:
    """Return the limit for a caller with an identity. Raise for a bad value.

    Only a key with an identity can select this limit, so another key is an error
    and not a limit that never applies. A None value is a missing value, as in Rust.
    """
    if not isinstance(authenticated, dict):
        raise TypeError(
            f"rate_limit authenticated must be a dict, got {type(authenticated).__name__} {authenticated!r}"
        )
    for name in authenticated:
        if not isinstance(name, str):
            raise TypeError(f"rate_limit authenticated keys must be str, got {type(name).__name__} {name!r}")
    unknown = set(authenticated) - {"rps", "burst"}
    if unknown:
        raise ValueError(f'rate_limit authenticated holds only "rps" and "burst", got {sorted(unknown)!r}')
    # Rust reads a None value as a missing value, before it checks for an empty dict.
    values = {name: value for name, value in authenticated.items() if value is not None}
    if not values:
        raise ValueError('rate_limit authenticated must give "rps" or "burst"')
    if key.lower() not in ("user", "api_key"):
        raise ValueError(f'rate_limit authenticated needs key="user" or key="api_key", got {key!r}')
    auth_rps = _rate_limit_count("authenticated rps", values.get("rps", rps))
    if values.get("burst") is None:
        auth_burst = min(auth_rps * 2, _U32_MAX)
    else:
        auth_burst = _rate_limit_count("authenticated burst", values["burst"])
    return {"rps": auth_rps, "burst": auth_burst}


def rate_limit(rps: int = 100, burst: int | None = None, key: str = "ip", authenticated: dict[str, int] | None = None):
    """
    Rate limiting decorator (Rust-accelerated).

    This middleware is handled in Rust for maximum performance.
    No Python overhead in the hot path.

    With `key="ip"`, Bolt keys on the peer address of the connection. A client
    can send `X-Forwarded-For` itself, so Bolt ignores that header by default.
    Behind a proxy, list the proxy in `settings.BOLT_TRUSTED_PROXIES`:

        BOLT_TRUSTED_PROXIES = ["10.0.0.0/8"]

    Bolt then reads `X-Forwarded-For` from the right and takes the first entry
    that is not a listed proxy. Without the setting, every caller behind the
    proxy shares one bucket.

    `key="user"` counts per authenticated identity and `key="api_key"` counts
    per authenticated API key. Both run after authentication. A caller with no
    identity is counted per client address. Both need an auth backend on the
    route or the API; the server refuses to start without one.

    `authenticated` gives a caller with an identity a limit of its own, for
    example a higher one for signed-in callers of a public route:

        @rate_limit(rps=2, burst=4, key="user", authenticated={"rps": 20, "burst": 40})

    An identity is a verified JWT with a `sub` claim or a valid API key. A
    session user has no identity in Rust. A caller with no identity keeps the
    base limit, per client address. Each limit has its own buckets. It needs
    `key="user"` or `key="api_key"`. Startup also refuses `authenticated` when
    no auth backend can give the identity of the key, such as a session
    backend alone for `key="user"`. A missing `rps` defaults to the base
    `rps`, and a missing `burst` to twice the limit's `rps`.

    Args:
        rps: Requests per second limit. An int of 1 or more.
        burst: Burst capacity. An int of 1 or more (defaults to 2x rps).
        key: Rate limit key strategy ("ip", "user", "api_key", or header name)
        authenticated: Limit for a caller with an identity, as {"rps": int,
            "burst": int}, with each entry optional.

    Raises:
        TypeError: rps, burst or authenticated is not an int or a dict, or key
            is not a str.
        ValueError: rps or burst is outside 1 to 4294967295, key is empty or
            is not a valid header name, authenticated is empty or holds another
            entry, authenticated is given with a key that has no identity, or
            the route already has a @rate_limit. Startup also raises ValueError
            when no auth backend gives the identity of the key.

    Example:
        @api.get("/api/data")
        @rate_limit(rps=1000, burst=2000, key="ip")
        async def get_data(request: Request) -> dict:
            return {"data": [...]}
    """

    # Check the values here. Rust cannot read a bad value, and the route must
    # not get another limit than the one its author gave.
    config = _checked_rate_limit_config(rps, burst, key, authenticated)

    def decorator(func):
        _reject_second_config(func, "rate_limit")
        if not hasattr(func, "__bolt_middleware__"):
            func.__bolt_middleware__ = []
        note_config_decorator(func, "rate_limit")
        func.__bolt_middleware__.append(dict(config))
        return func

    return decorator


# What to do in place of a second config of one type on a function.
_SECOND_CONFIG_ADVICE = {
    "cors": "Merge the origins into one @cors",
    "rate_limit": "Keep one @rate_limit with the limit of the route",
}


def _reject_second_config(handler: Callable, mw_type: Any) -> None:
    """Raise ValueError when the handler already has a config of this type: cors or rate_limit.

    Two configs of one type on one route have no clear order: Rust uses one of
    them and drops the other. The config stays on the function, so one
    function cannot serve two routes with different configs.
    """
    if mw_type not in ("cors", "rate_limit"):
        return
    if any(isinstance(mw, dict) and mw.get("type") == mw_type for mw in getattr(handler, "__bolt_middleware__", ())):
        raise ValueError(
            f"The function already has a @{mw_type}. {_SECOND_CONFIG_ADVICE[mw_type]}, "
            "or give each route its own function."
        )


def _cors_str_list(where: str, name: str, value: Any) -> list[str]:
    """Return a str or a sequence of str as a list of str.

    Any other type raises TypeError here, at decoration, with the name of the argument.
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise TypeError(f"{where} {name} must be a str or a list of str, not {type(value).__name__}")
    items = list(value)
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"{where} {name} must hold only str, not {type(item).__name__}")
    return items


def _cors_name_list(where: str, name: str, value: Any) -> list[str] | None:
    """Return the methods or a header list of a cors config as a list of str. None stays None.

    A str raises TypeError. It is not one name here, and it is not a sequence of characters.
    """
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
        raise TypeError(f"{where} {name} must be a list of str, not {type(value).__name__} {value!r}")
    items = list(value)
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"{where} {name} must hold only str, not {type(item).__name__} {item!r}")
    return items


# Rust keeps max_age in a u32.
_CORS_MAX_AGE_LIMIT = 2**32 - 1


def _checked_cors_config(
    where: str,
    *,
    origins: Any = None,
    origin_regexes: Any = None,
    methods: Any = None,
    headers: Any = None,
    expose_headers: Any = None,
    credentials: Any = False,
    max_age: Any = 3600,
    require_origins: bool = True,
) -> dict[str, Any]:
    """Return the cors config that Rust reads. Raise for a bad value.

    @cors and a cors dict both use this check. `where` names the form in the
    error. The config must not get the default of an option when its author
    gave another value.
    """
    method_list = _cors_name_list(where, "methods", methods)
    header_list = _cors_name_list(where, "headers", headers)
    expose_list = _cors_name_list(where, "expose_headers", expose_headers)
    if not isinstance(credentials, bool):
        raise TypeError(f"{where} credentials must be a bool, not {type(credentials).__name__} {credentials!r}")
    if isinstance(max_age, bool) or not isinstance(max_age, int):
        raise TypeError(f"{where} max_age must be an int, not {type(max_age).__name__} {max_age!r}")
    if not 0 <= max_age <= _CORS_MAX_AGE_LIMIT:
        raise ValueError(f"{where} max_age must be from 0 to {_CORS_MAX_AGE_LIMIT}, got {max_age}")

    # A str is one origin or one pattern, not a sequence of characters.
    origin_list = _cors_str_list(where, "origins", origins)
    regex_list = _cors_str_list(where, "origin_regexes", origin_regexes)

    # SECURITY: Require explicit origins - an empty route config is a common mistake.
    # An empty list would use the global settings, which the route replaces.
    if require_origins and not origin_list and not regex_list:
        raise ValueError(
            f"{where} requires an 'origins' or 'origin_regexes' argument. Examples:\n"
            "  @cors(origins=['https://example.com'])  # Specific origin\n"
            "  @cors(origins=['*'])  # Allow all origins\n"
            "  @cors(origin_regexes=[r'^https://\\w+\\.example\\.com$'])  # Origin patterns\n"
            "\n"
            "If you want to use global CORS settings from Django (CORS_ALLOWED_ORIGINS),\n"
            "simply remove the @cors decorator - global config applies automatically."
        )

    # SECURITY: An empty pattern matches every origin.
    if any(not pattern for pattern in regex_list):
        raise ValueError(f"{where} origin_regexes holds an empty pattern, which matches every origin.")

    config = {
        "type": "cors",
        "origins": origin_list,
        "origin_regexes": regex_list,
        "methods": method_list or ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "QUERY"],
        "headers": header_list,
        "credentials": credentials,
        "max_age": max_age,
    }
    if expose_list is not None:
        config["expose_headers"] = expose_list
    return config


def cors(
    origins: list[str] | str = None,
    methods: list[str] = None,
    headers: list[str] = None,
    credentials: bool = False,
    max_age: int = 3600,
    origin_regexes: list[str] | str | None = None,
):
    """
    CORS configuration decorator (Rust-accelerated).

    This middleware is handled in Rust for maximum performance.
    CORS preflight requests are handled without Python overhead.

    The origins and origin_regexes of the route are its complete allow list. The route does
    not use CORS_ALLOWED_ORIGINS or CORS_ALLOWED_ORIGIN_REGEXES.

    Args:
        origins: Allowed origins (REQUIRED unless origin_regexes is given). Use ["*"] for all
                 origins, or specific origins like ["https://example.com"]. For global config,
                 use Django settings instead.
        origin_regexes: Patterns for allowed origins, as in CORS_ALLOWED_ORIGIN_REGEXES. Start
                 each pattern with ^ and end it with $. Patterns use the syntax of the Rust
                 regex crate, which has no look-around and no back-references. A pattern
                 that does not compile stops startup with ValueError.
        methods: Allowed methods, as a list of str (default: GET, POST, PUT, PATCH, DELETE,
                 OPTIONS, QUERY)
        headers: Allowed headers, as a list of str (default: Content-Type, Authorization)
        credentials: Allow credentials (cannot be combined with wildcard "*"). A bool.
        max_age: Preflight cache duration in seconds (default: 3600). An int of 0 or more.

    Examples:
        @cors(origins=["https://example.com"])
        async def my_endpoint(): ...

        @cors(origins=["*"])  # Allow all origins
        async def public_endpoint(): ...

        @cors(origins=["https://app.example.com"], credentials=True)
        async def with_cookies(): ...

        @cors(origin_regexes=[r"^https://[a-z]+\\.example\\.com$"])
        async def tenant_endpoint(): ...

    Raises:
        ValueError: If origins and origin_regexes are both missing or empty (empty @cors() is not allowed),
            if a pattern is empty, if max_age is less than 0 or too large, or if the route
            already has a @cors
        TypeError: If origins or origin_regexes holds a value that is not a str, if methods or
            headers is not a list of str, if credentials is not a bool, or if max_age is not an int
    """

    def decorator(func):
        note_config_decorator(func, "cors")
        config = _checked_cors_config(
            "@cors()",
            origins=origins,
            origin_regexes=origin_regexes,
            methods=methods,
            headers=headers,
            credentials=credentials,
            max_age=max_age,
        )

        _reject_second_config(func, "cors")
        if not hasattr(func, "__bolt_middleware__"):
            func.__bolt_middleware__ = []

        # SECURITY: Validate wildcard + credentials
        if "*" in config["origins"] and credentials:
            warnings.warn(
                "CORS misconfiguration: Cannot use wildcard '*' with credentials=True. "
                "This violates the CORS specification. Please specify explicit origins.",
                RuntimeWarning,
                stacklevel=2,
            )

        func.__bolt_middleware__.append(config)
        return func

    return decorator


def skip_middleware(*middleware_names: str | type):
    """
    Skip specific middleware for this route.

    Args:
        middleware_names: Names of middleware to skip. A name is "cors",
            "rate_limit" or "compression" for a Rust middleware. For a Python
            middleware, a name is the name or the dotted path of its class or
            function, or the class itself. "*" skips each Bolt middleware,
            Python and Rust. "*" does not skip a Django middleware. Give the
            name of a Django middleware class, or the class, to skip it, for
            example "CsrfViewMiddleware". A name ignores the letter case.

    Raises:
        TypeError: A value is not a str or a class.

    Examples:
        @api.get("/no-compression")
        @skip_middleware("compression")
        async def no_compress():
            return {"data": "large response without compression"}

        @api.get("/raw")
        @skip_middleware("*")
        async def raw_endpoint():
            return {"raw": True}

        @api.get("/minimal")
        @skip_middleware("cors", "compression", "TimingMiddleware")
        async def minimal():
            return {"fast": True}
    """

    # Keep each name in lower case, and a class as its dotted path. Rust reads
    # the names as a list of str and compares them in lower case.
    names: list[str] = []
    for name in middleware_names:
        if isinstance(name, type):
            name = f"{name.__module__}.{name.__qualname__}"
        elif not isinstance(name, str):
            raise TypeError(
                "@skip_middleware() takes the name of a middleware or a middleware class, "
                f"not {type(name).__name__} {name!r}"
            )
        names.append(name.lower())

    def decorator(func):
        note_config_decorator(func, "skip_middleware")
        if not hasattr(func, "__bolt_skip_middleware__"):
            func.__bolt_skip_middleware__ = set()
        func.__bolt_skip_middleware__.update(names)
        return func

    return decorator


def no_compress(func):
    """
    Disable compression for this route.

    Shorthand for @skip_middleware("compression").

    Examples:
        @api.get("/stream")
        @no_compress
        async def stream_data():
            # Compression would slow down streaming
            return StreamingResponse(...)
    """
    return skip_middleware("compression")(func)


# ═══════════════════════════════════════════════════════════════════════════
# Built-in Python Middleware
# ═══════════════════════════════════════════════════════════════════════════


class TimingMiddleware(BaseMiddleware):
    """
    Adds request timing information (Django-style).

    Adds to request.state:
        - request_id: Unique request identifier
        - start_time: Request start timestamp

    Adds response headers:
        - X-Request-ID: Request identifier
        - X-Response-Time: Time taken in seconds

    Example:
        api = BoltAPI(middleware=[TimingMiddleware])

        @api.get("/")
        async def index(request: Request) -> dict:
            request_id = request.state.get("request_id")
            return {"request_id": request_id}
    """

    async def process_request(self, request: Request) -> Response:
        request_id = str(uuid.uuid4())
        start_time = time.perf_counter()

        request.state["request_id"] = request_id
        request.state["start_time"] = start_time
        response = await self.get_response(request)

        elapsed = time.perf_counter() - start_time
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Response-Time"] = f"{elapsed:.4f}s"

        return response


class LoggingMiddleware(BaseMiddleware):
    """
    Logs request and response information (Django-style).

    Configurable log levels and formats.
    Excludes health/metrics endpoints by default.

    Example:
        api = BoltAPI(middleware=[LoggingMiddleware])
    """

    exclude_paths = ["/health", "/metrics", "/docs", "/openapi.json"]

    def __init__(
        self,
        get_response: GetResponse,
        logger: logging.Logger | None = None,
        log_body: bool = False,
        log_headers: bool = False,
        log_level: int = logging.INFO,
    ):
        super().__init__(get_response)
        self.logger = logger or logging.getLogger("django_bolt.requests")
        self.log_body = log_body
        self.log_headers = log_headers
        self.log_level = log_level

    async def process_request(self, request: Request) -> Response:
        # Log request
        log_data = {
            "method": request.method,
            "path": request.path,
        }
        if request.query:
            log_data["query"] = dict(request.query)
        if self.log_headers:
            log_data["headers"] = dict(request.headers)
        if self.log_body and request.body:
            log_data["body_size"] = len(request.body)

        self.logger.log(self.log_level, f"Request: {log_data}")

        # Process request
        start_time = time.perf_counter()
        response = await self.get_response(request)
        elapsed = time.perf_counter() - start_time

        # Log response
        self.logger.log(
            self.log_level, f"Response: {response.status_code} for {request.method} {request.path} ({elapsed:.4f}s)"
        )

        return response


class ErrorHandlerMiddleware(BaseMiddleware):
    """
    Global error handler middleware (Django-style).

    Catches exceptions and converts them to appropriate HTTP responses.
    Should be one of the first middleware in the chain.

    Example:
        api = BoltAPI(middleware=[ErrorHandlerMiddleware])
    """

    def __init__(self, get_response: GetResponse, debug: bool = False):
        super().__init__(get_response)
        self.debug = debug
        self.logger = logging.getLogger("django_bolt.errors")

    async def process_request(self, request: Request) -> Response:
        try:
            return await self.get_response(request)
        except (HTTPException, ValidationException, msgspec.ValidationError):
            # An HTTP exception or a validation error is not a server fault. Bolt answers it.
            raise
        except Exception as e:
            self.logger.exception(f"Unhandled exception: {e}")

            detail = traceback.format_exc() if self.debug else "Internal Server Error"

            raise HTTPException(500, detail) from None


__all__ = [
    # Protocols and base classes
    "MiddlewareProtocol",
    "BaseMiddleware",
    "Middleware",
    "GetResponse",
    "MiddlewareType",
    "FunctionMiddlewareSpec",
    "normalize_middleware_specs",
    # Decorators
    "middleware",
    "rate_limit",
    "cors",
    "skip_middleware",
    "no_compress",
    # Built-in middleware (Python)
    "TimingMiddleware",
    "LoggingMiddleware",
    "ErrorHandlerMiddleware",
]
