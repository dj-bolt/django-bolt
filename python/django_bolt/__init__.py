"""
Django-Bolt: High-performance API framework for Django.

Provides Rust-powered API endpoints with 60k+ RPS performance, integrating
with existing Django projects via Actix Web, PyO3, and msgspec.

Quick Start:
    from django_bolt import BoltAPI, Request

    api = BoltAPI()

    @api.get("/hello")
    async def hello(request: Request) -> dict:
        return {"message": "Hello, World!"}

Authentication:
    from django_bolt import BoltAPI, IsAuthenticated, JWTAuthentication, Request

    api = BoltAPI()

    @api.get("/profile", auth=[JWTAuthentication()], guards=[IsAuthenticated()])
    async def profile(request: Request) -> dict:
        user = await request.auser()
        return {"email": user.email}

Middleware:
    from django_bolt import BoltAPI
    from django_bolt.middleware import (
        DjangoMiddleware,
        TimingMiddleware,
        LoggingMiddleware,
    )
    from django.contrib.sessions.middleware import SessionMiddleware
    from django.contrib.auth.middleware import AuthenticationMiddleware

    api = BoltAPI(
        middleware=[
            DjangoMiddleware(SessionMiddleware),
            DjangoMiddleware(AuthenticationMiddleware),
            TimingMiddleware,
            LoggingMiddleware,
        ]
    )
"""

from importlib import import_module as _import_module
from typing import TYPE_CHECKING as _TYPE_CHECKING

# Keep ORM hooks and the connection_created receiver available during Django
# app discovery, before any AppConfig.ready() can open a connection.
from . import async_orm as async_orm
from . import status_codes as status

# Importing a submodule automatically assigns it to the package. Bind the
# decorator after that assignment so either import order yields the function.
from .middleware import middleware as middleware

if _TYPE_CHECKING:
    from .api import BoltAPI

    # Auth module
    from .auth import (
        # Guards/Permissions
        AllowAny,
        APIKeyAuthentication,
        AuthContext,
        # JWT Token & Utilities
        CurrentUser,
        IsAuthenticated,
        # Authentication backends
        JWTAuthentication,
        OptionalCurrentUser,
        Requires,
        SessionAuthentication,
        Token,
        create_jwt_for_user,
        extract_user_id_from_context,
        get_auth_context,
        get_current_user,
    )

    # Cookies module
    from .cookies import Cookie

    # Datastructures
    from .datastructures import UploadFile

    # Decorators module
    from .decorators import action

    # Enums module
    from .enums import FileSize, MediaType

    # Middleware module
    from .middleware import (
        BaseMiddleware,
        CompressionConfig,
        # Django compatibility
        DjangoMiddleware,
        ErrorHandlerMiddleware,
        LoggingMiddleware,
        Middleware,
        # Protocols and base classes
        MiddlewareProtocol,
        # Built-in middleware (Python)
        TimingMiddleware,
        cors,
        # Decorators
        no_compress,
        rate_limit,
        skip_middleware,
    )

    # OpenAPI module
    from .openapi import (
        JsonRenderPlugin,
        OpenAPIConfig,
        RapidocRenderPlugin,
        RedocRenderPlugin,
        ScalarRenderPlugin,
        StoplightRenderPlugin,
        SwaggerRenderPlugin,
        YamlRenderPlugin,
    )

    # Pagination module
    from .pagination import (
        CursorPagination,
        LimitOffsetPagination,
        PageNumberPagination,
        PaginatedResponse,
        PaginationBase,
        paginate,
    )
    from .params import Depends

    # Type-safe Request object
    from .request import Request
    from .responses import (
        JSON,
        EventSourceResponse,
        Response,
        ServerSentEvent,
        StreamingResponse,
        format_sse_event,
    )
    from .router import Router
    from .types import (
        APIKeyAuth,
        DjangoModel,
        JWTClaims,
        TimingState,
        TracingState,
        UserType,
    )

    # Types and protocols
    from .types import (
        Request as RequestProtocol,  # Protocol for type checking
    )

    # Views module
    from .views import (
        APIView,
        CreateMixin,
        DestroyMixin,
        ListMixin,
        ModelViewSet,
        PartialUpdateMixin,
        ReadOnlyModelViewSet,
        RetrieveMixin,
        UpdateMixin,
        ViewSet,
    )

    # WebSocket module
    from .websocket import (
        CloseCode,
        WebSocket,
        WebSocketClose,
        WebSocketDisconnect,
        WebSocketException,
        WebSocketState,
    )

# Keep Django's standalone ORM independent of HTTP, auth and OpenAPI.
_MODULES = {
    "api": ("BoltAPI",),
    "auth": (
        "AllowAny",
        "APIKeyAuthentication",
        "AuthContext",
        "CurrentUser",
        "IsAuthenticated",
        "JWTAuthentication",
        "OptionalCurrentUser",
        "Requires",
        "SessionAuthentication",
        "Token",
        "create_jwt_for_user",
        "extract_user_id_from_context",
        "get_auth_context",
        "get_current_user",
    ),
    "cookies": ("Cookie",),
    "datastructures": ("UploadFile",),
    "decorators": ("action",),
    "enums": ("FileSize", "MediaType"),
    "middleware": (
        "BaseMiddleware",
        "CompressionConfig",
        "DjangoMiddleware",
        "ErrorHandlerMiddleware",
        "LoggingMiddleware",
        "Middleware",
        "MiddlewareProtocol",
        "TimingMiddleware",
        "cors",
        "no_compress",
        "rate_limit",
        "skip_middleware",
    ),
    "openapi": (
        "JsonRenderPlugin",
        "OpenAPIConfig",
        "RapidocRenderPlugin",
        "RedocRenderPlugin",
        "ScalarRenderPlugin",
        "StoplightRenderPlugin",
        "SwaggerRenderPlugin",
        "YamlRenderPlugin",
    ),
    "pagination": (
        "CursorPagination",
        "LimitOffsetPagination",
        "PageNumberPagination",
        "PaginatedResponse",
        "PaginationBase",
        "paginate",
    ),
    "params": ("Depends",),
    "request": ("Request",),
    "responses": (
        "JSON",
        "EventSourceResponse",
        "Response",
        "ServerSentEvent",
        "StreamingResponse",
        "format_sse_event",
    ),
    "router": ("Router",),
    "types": ("APIKeyAuth", "DjangoModel", "JWTClaims", "TimingState", "TracingState", "UserType", "RequestProtocol"),
    "views": (
        "APIView",
        "CreateMixin",
        "DestroyMixin",
        "ListMixin",
        "ModelViewSet",
        "PartialUpdateMixin",
        "ReadOnlyModelViewSet",
        "RetrieveMixin",
        "UpdateMixin",
        "ViewSet",
    ),
    "websocket": (
        "CloseCode",
        "WebSocket",
        "WebSocketClose",
        "WebSocketDisconnect",
        "WebSocketException",
        "WebSocketState",
    ),
}
_EXPORTS = {name: module for module, names in _MODULES.items() for name in names}
_SUBMODULES = set(_MODULES) | {
    "admin",
    "analysis",
    "dependencies",
    "error_handlers",
    "exceptions",
    "logging",
    "middleware_response",
    "serialization",
    "serializers",
    "typing",
}


def __getattr__(name: str):
    if name in _SUBMODULES:
        return _import_module(f".{name}", __name__)
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    target = "Request" if name == "RequestProtocol" else name
    value = getattr(_import_module(f".{module}", __name__), target)
    globals()[name] = value
    return value


def __dir__():
    return sorted(globals().keys() | _SUBMODULES | _EXPORTS.keys())


__all__ = [
    # Core
    "BoltAPI",
    "Request",
    "Response",
    "JSON",
    "StreamingResponse",
    "EventSourceResponse",
    "ServerSentEvent",
    "format_sse_event",
    "CompressionConfig",
    "Cookie",
    "Depends",
    "UploadFile",
    # Enums
    "MediaType",
    "FileSize",
    # Router
    "Router",
    # Types
    "RequestProtocol",
    "UserType",
    "AuthContext",
    "DjangoModel",
    "JWTClaims",
    "APIKeyAuth",
    "TimingState",
    "TracingState",
    # Views
    "APIView",
    "ViewSet",
    "ModelViewSet",
    "ReadOnlyModelViewSet",
    "ListMixin",
    "RetrieveMixin",
    "CreateMixin",
    "UpdateMixin",
    "PartialUpdateMixin",
    "DestroyMixin",
    # Pagination
    "PaginationBase",
    "PageNumberPagination",
    "LimitOffsetPagination",
    "CursorPagination",
    "PaginatedResponse",
    "paginate",
    # Decorators
    "action",
    # Auth - Authentication
    "JWTAuthentication",
    "APIKeyAuthentication",
    "SessionAuthentication",
    "AuthContext",
    # Auth - Guards/Permissions
    "AllowAny",
    "IsAuthenticated",
    "Requires",
    # Middleware - Protocols and base classes
    "MiddlewareProtocol",
    "BaseMiddleware",
    "Middleware",
    # Middleware - Decorators
    "middleware",
    "rate_limit",
    "cors",
    "skip_middleware",
    "no_compress",
    # Middleware - Built-in (Python)
    "TimingMiddleware",
    "LoggingMiddleware",
    "ErrorHandlerMiddleware",
    # Middleware - Django compatibility
    "DjangoMiddleware",
    # Auth - JWT Token & Utilities
    "Token",
    "create_jwt_for_user",
    "get_current_user",
    "CurrentUser",
    "OptionalCurrentUser",
    "extract_user_id_from_context",
    "get_auth_context",
    # OpenAPI
    "OpenAPIConfig",
    "SwaggerRenderPlugin",
    "RedocRenderPlugin",
    "ScalarRenderPlugin",
    "RapidocRenderPlugin",
    "StoplightRenderPlugin",
    "JsonRenderPlugin",
    "YamlRenderPlugin",
    # Status codes
    "status",
    # WebSocket
    "WebSocket",
    "WebSocketState",
    "WebSocketDisconnect",
    "WebSocketClose",
    "WebSocketException",
    "CloseCode",
]
