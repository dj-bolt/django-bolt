"""Pure class-view expansion for `@api.view`, `@api.viewset`, `@router.view`, `@router.viewset`.

This module has no `BoltAPI` dependency. It returns `ClassRoute`s. Callers register
them with `BoltAPI._route_decorator` or `Router._add`.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_type_hints

from ._view_context import _current_action, _current_request
from .analysis import annotation_globals
from .decorators import _RESPONSE_MODEL_UNSET, ActionHandler
from .pagination import paginate
from .views import APIView, ViewSet, _copy_route_middleware, _layer, _plan_request_argument


@dataclass
class ClassRoute:
    """One HTTP route generated from a class-based view."""

    method: str
    path: str
    handler: Callable
    kwargs: dict[str, Any]


def _join_viewset_path(base: str, *segments: str) -> str:
    """Join viewset path segments with one slash, preserving its trailing slash."""
    joined = "/".join((base.rstrip("/"), *segments))
    return joined + "/" if base.endswith("/") and base != "/" else joined


def _first_not_none(*values: Any) -> Any:
    for value in values:
        if value is not None:
            return value
    return None


def _merged_guards(explicit: list[Any] | None, handler: Callable, router: list[Any] | None = None) -> list[Any] | None:
    if explicit is not None:
        return explicit
    if hasattr(handler, "__bolt_guards__"):
        return handler.__bolt_guards__
    return router


def _merged_auth(explicit: list[Any] | None, handler: Callable, router: list[Any] | None = None) -> list[Any] | None:
    if explicit is not None:
        return explicit
    if hasattr(handler, "__bolt_auth__"):
        return handler.__bolt_auth__
    return router


def _merged_status_code(explicit: int | None, handler: Callable, default: int | None = None) -> int | None:
    if explicit is not None:
        return explicit
    if hasattr(handler, "__bolt_status_code__"):
        return handler.__bolt_status_code__
    return default


def expand_api_view(
    view_cls: type[APIView],
    path: str,
    *,
    name: str | None = None,
    methods: list[str] | None = None,
    guards: list[Any] | None = None,
    auth: list[Any] | None = None,
    status_code: int | None = None,
    tags: list[str] | None = None,
    include_in_schema: bool | None = None,
    validate_response: bool | None = None,
    deprecated: bool = False,
    _router_middleware: list[Any] | None = None,
    _router_auth: list[Any] | None = None,
    _router_guards: list[Any] | None = None,
    _router_tags: list[str] | None = None,
) -> list[ClassRoute]:
    """Expand an `APIView` subclass into method routes. No `BoltAPI` needed."""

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
        if not methods:
            raise ValueError(
                f"methods of Router.view() is empty, so {view_cls.__name__} would have no route. "
                "Leave out methods to register each method that the class implements."
            )
        # Validate requested methods are implemented
        methods_to_register = [m.lower() for m in methods]
        available = {m.lower() for m in view_cls.get_allowed_methods()}
        for method in methods_to_register:
            if method not in available:
                raise ValueError(f"View class {view_cls.__name__} does not implement method '{method}'")

    # Class attribute is the middle layer: decorator kwarg > class > API.
    merged_include_in_schema = _layer(include_in_schema, view_cls.include_in_schema)
    merged_tags = _router_tags if tags is None and _router_tags is not None else tags

    # Register each method
    routes: list[ClassRoute] = []
    for method in methods_to_register:
        method_upper = method.upper()

        # Create handler using as_view()
        handler = view_cls.as_view(method)

        # Merge guards: route-level overrides class-level
        merged_guards = _merged_guards(guards, handler, _router_guards)

        # Merge auth: route-level overrides class-level
        merged_auth = _merged_auth(auth, handler, _router_auth)

        # Merge status_code: route-level overrides class-level
        merged_status_code = _merged_status_code(status_code, handler)

        merged_validate_response = _first_not_none(
            validate_response,
            getattr(handler, "validate_response", None),
            getattr(handler, "__bolt_validate_response__", None),
        )

        # A view's methods all share one path, so the name applies to each.
        # When unnamed, fall back to the verbatim class name and mark it
        # non-explicit so it can't collide-error with an explicit route.
        view_name = name if name is not None else view_cls.__name__
        kwargs: dict[str, Any] = {
            "name": view_name,
            "_name_explicit": name is not None,
            "response_model": _RESPONSE_MODEL_UNSET,  # Use method's return annotation
            "status_code": merged_status_code,
            "validate_response": merged_validate_response,
            "guards": merged_guards,
            "auth": merged_auth,
            "tags": merged_tags,
            "include_in_schema": merged_include_in_schema,
            "deprecated": deprecated,
        }
        if _router_middleware is not None:
            kwargs["_router_middleware"] = _router_middleware

        routes.append(ClassRoute(method_upper, path, handler, kwargs))

    return routes


def _infer_viewset_serializer_class(viewset_cls: type[ViewSet], action_name: str) -> Any:
    """
    Best-effort serializer inference for unannotated viewset actions.

    Called at registration time (no request context), so ``self.action``
    is unavailable. We pass *action_name* explicitly instead.
    """
    token = _current_action.set(action_name)
    try:
        view_instance = viewset_cls()
        return view_instance.get_serializer_class(action_name)
    except (AttributeError, LookupError, TypeError, ValueError):
        return _RESPONSE_MODEL_UNSET
    finally:
        _current_action.reset(token)


def expand_viewset(
    viewset_cls: type[ViewSet],
    path: str,
    *,
    name: str | None = None,
    guards: list[Any] | None = None,
    auth: list[Any] | None = None,
    status_code: int | None = None,
    lookup_field: str = "pk",
    tags: list[str] | None = None,
    include_in_schema: bool | None = None,
    validate_response: bool | None = None,
    deprecated: bool = False,
    _router_middleware: list[Any] | None = None,
    _router_auth: list[Any] | None = None,
    _router_guards: list[Any] | None = None,
    _router_tags: list[str] | None = None,
) -> list[ClassRoute]:
    """Expand a `ViewSet` subclass into standard + custom-action routes."""

    # Validate that viewset_cls is a ViewSet subclass
    if not issubclass(viewset_cls, ViewSet):
        raise TypeError(f"ViewSet class {viewset_cls.__name__} must inherit from ViewSet")

    # Use lookup_field from ViewSet class if not provided
    actual_lookup_field = lookup_field
    if actual_lookup_field == "pk" and hasattr(viewset_cls, "lookup_field"):
        actual_lookup_field = viewset_cls.lookup_field

    # Reverse-name base for all generated routes. Both an explicit name and
    # the class-name fallback are used verbatim.
    vs_base = name if name is not None else viewset_cls.__name__
    view_kwargs = {} if actual_lookup_field == viewset_cls.lookup_field else {"lookup_field": actual_lookup_field}

    # Class attribute is the middle layer: decorator kwarg > class > API.
    merged_include_in_schema = _layer(include_in_schema, viewset_cls.include_in_schema)
    merged_tags = tags if tags is not None else _router_tags

    routes: list[ClassRoute] = []

    # Define standard action mappings with HTTP-compliant status codes
    # Format: action_name: (method, path, default_status_code)
    action_routes = {
        # Collection routes (no pk)
        "list": ("GET", path, None),
        "create": ("POST", path, 201),
        # Detail routes (with pk)
        "retrieve": ("GET", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), None),
        "update": ("PUT", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), None),
        "partial_update": ("PATCH", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), None),
        "destroy": ("DELETE", _join_viewset_path(path, f"{{{actual_lookup_field}}}"), 204),
    }

    # Register routes for each implemented action
    for action_name, (http_method, route_path, action_status_code) in action_routes.items():
        # Check if the viewset implements this action
        if not hasattr(viewset_cls, action_name):
            continue

        action_method = getattr(viewset_cls, action_name)
        if isinstance(action_method, ActionHandler) or not inspect.isfunction(action_method):
            continue

        # Use action name (e.g., "list") not HTTP method name (e.g., "get")
        handler = viewset_cls.as_view(http_method.lower(), action=action_name, **view_kwargs)

        # Merge guards and auth
        merged_guards = _merged_guards(guards, handler, _router_guards)
        merged_auth = _merged_auth(auth, handler, _router_auth)

        # Status code priority: explicit status_code param > handler attribute > action default
        merged_status_code = _merged_status_code(status_code, handler, action_status_code)

        # Check for response_model on the method or original handler
        method_response_model = getattr(action_method, "response_model", _RESPONSE_MODEL_UNSET)
        if method_response_model is _RESPONSE_MODEL_UNSET:
            original = getattr(handler, "__original_handler__", None)
            if original is not None:
                method_response_model = getattr(original, "response_model", _RESPONSE_MODEL_UNSET)

        # Extract response model from type hints if not already determined
        if method_response_model is _RESPONSE_MODEL_UNSET:
            type_hints = get_type_hints(handler, globalns=annotation_globals(handler), include_extras=True)
            method_response_model = type_hints.get("return", _RESPONSE_MODEL_UNSET)

        # Fallback to the viewset's serializer class when possible, but
        # don't let dynamic runtime selection crash registration.
        if method_response_model is _RESPONSE_MODEL_UNSET:
            inferred_serializer = _infer_viewset_serializer_class(
                viewset_cls,
                action_name if action_name == "list" else "retrieve",
            )
            if inferred_serializer is not _RESPONSE_MODEL_UNSET:
                if action_name == "list":
                    method_response_model = list[inferred_serializer]
                elif action_name != "destroy":
                    method_response_model = inferred_serializer

        original = getattr(handler, "__original_handler__", None)
        merged_validate_response = _first_not_none(
            validate_response,
            getattr(action_method, "validate_response", None),
            getattr(original, "validate_response", None) if original is not None else None,
            getattr(handler, "__bolt_validate_response__", None),
        )

        # Apply pagination decorator for list actions when  handler is not paginated and pagination class is configured
        if action_name == "list" and not getattr(handler, "__paginated__", False) and viewset_cls.pagination_class:
            handler = paginate(viewset_cls.pagination_class)(handler)

        # Derive route name from the viewset base + verbatim action suffix
        # (e.g. "user-list", "user-retrieve", "user-partial_update").
        route_name = f"{vs_base}-{action_name}"

        # Generated names are non-explicit so they don't shadow or
        # collide-error with explicitly named routes.
        kwargs: dict[str, Any] = {
            "name": route_name,
            "_name_explicit": name is not None,
            "response_model": method_response_model,
            "status_code": merged_status_code,
            "validate_response": merged_validate_response,
            "guards": merged_guards,
            "auth": merged_auth,
            "tags": merged_tags,
            "include_in_schema": merged_include_in_schema,
            "deprecated": deprecated,
        }
        if _router_middleware is not None:
            kwargs["_router_middleware"] = _router_middleware

        routes.append(ClassRoute(http_method, route_path, handler, kwargs))

    # Scan for custom actions (@action decorator)
    routes.extend(
        iter_custom_actions(
            viewset_cls,
            base_path=path,
            lookup_field=actual_lookup_field,
            include_in_schema=merged_include_in_schema,
            base_name=vs_base,
            base_name_explicit=name is not None,
            _router_middleware=_router_middleware,
            _router_auth=_router_auth,
            _router_guards=_router_guards,
            _router_tags=_router_tags,
            deprecated=deprecated,
            view_kwargs=view_kwargs,
            guards=guards,
            auth=auth,
            status_code=status_code,
            validate_response=validate_response,
            tags=merged_tags,
        )
    )

    return routes


def iter_custom_actions(
    view_cls: type,
    base_path: str | None,
    lookup_field: str | None,
    base_name: str | None = None,
    base_name_explicit: bool = False,
    include_in_schema: bool | None = None,
    deprecated: bool = False,
    _router_middleware: list[Any] | None = None,
    _router_auth: list[Any] | None = None,
    _router_guards: list[Any] | None = None,
    _router_tags: list[str] | None = None,
    view_kwargs: dict[str, Any] | None = None,
    guards: list[Any] | None = None,
    auth: list[Any] | None = None,
    status_code: int | None = None,
    validate_response: bool | None = None,
    tags: list[str] | None = None,
) -> list[ClassRoute]:
    """Return `@action` routes without registering them."""

    view_kwargs = view_kwargs or {}
    class_auth = auth if auth is not None else getattr(view_cls, "auth", None)
    class_guards = guards if guards is not None else getattr(view_cls, "guards", None)
    class_validate_response = (
        validate_response if validate_response is not None else getattr(view_cls, "validate_response", None)
    )
    class_status_code = status_code if status_code is not None else getattr(view_cls, "status_code", None)
    if class_auth is None:
        class_auth = _router_auth
    if class_guards is None:
        class_guards = _router_guards
    if tags is None:
        tags = _router_tags

    routes: list[ClassRoute] = []

    # Scan all attributes in the class
    for name in dir(view_cls):
        # Private attributes must be inspected statically: evaluating an
        # unrelated descriptor here could raise during route registration.
        if name.startswith("_"):
            if base_path is None and isinstance(inspect.getattr_static(view_cls, name), ActionHandler):
                raise ValueError(
                    f"Custom action {view_cls.__name__}.{name} uses @action decorator, "
                    f"but ViewSet was registered with router.view() instead of router.viewset(). "
                    f"Use router.viewset() for automatic action path generation."
                )
            continue

        attr = getattr(view_cls, name)

        # Check if it's an ActionHandler instance (decorated with @action)
        if not isinstance(attr, ActionHandler):
            continue

        # Validate that we have base_path for auto-generation
        if base_path is None:
            raise ValueError(
                f"Custom action {view_cls.__name__}.{name} uses @action decorator, "
                f"but ViewSet was registered with router.view() instead of router.viewset(). "
                f"Use router.viewset() for automatic action path generation."
            )

        # Extract the unbound function from the ActionHandler
        unbound_fn = attr.fn

        # Auto-generate route path based on detail flag
        # Instance-level action: /base_path/{lookup_field}/action_name
        # Example: /users/{id}/activate
        # Collection-level action: /base_path/action_name
        # Example: /users/active
        action_path = (
            _join_viewset_path(base_path, f"{{{lookup_field}}}", attr.path)
            if attr.detail
            else _join_viewset_path(base_path, attr.path)
        )

        sig = inspect.signature(unbound_fn)
        params, request_index, request_name, skip = _plan_request_argument(list(sig.parameters.values())[1:])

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
                    _action=name,
                    _request_index=request_index,
                    _request_name=request_name,
                    _skip=skip,
                    __view_kwargs=view_kwargs,
                    **kwargs,
                ):
                    """Wrapper for custom action method."""
                    _current_action.set(_action)
                    _current_request.set(args[_request_index] if _request_name is None else kwargs[_request_name])
                    view_instance = __view_cls(**__view_kwargs)
                    return await __unbound_fn(view_instance, *args[_skip:], **kwargs)

            else:

                def custom_action_handler(
                    *args,
                    __unbound_fn=unbound_fn,
                    __view_cls=view_cls,
                    _action=name,
                    _request_index=request_index,
                    _request_name=request_name,
                    _skip=skip,
                    __view_kwargs=view_kwargs,
                    **kwargs,
                ):
                    """Wrapper for custom action method."""
                    _current_action.set(_action)
                    _current_request.set(args[_request_index] if _request_name is None else kwargs[_request_name])
                    view_instance = __view_cls(**__view_kwargs)
                    return __unbound_fn(view_instance, *args[_skip:], **kwargs)

            # Preserve the planned request parameter in the public handler signature.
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
            # Preserve the pagination envelope metadata used by response analysis.
            if getattr(unbound_fn, "__paginated__", False):
                custom_action_handler.__paginated__ = True
                custom_action_handler.__pagination_class__ = unbound_fn.__pagination_class__
                custom_action_handler.__original_handler__ = unbound_fn

            # Merge class-level auth/guards with action-specific auth/guards
            # Action-specific takes precedence if explicitly set
            final_auth = attr.auth if attr.auth is not None else class_auth
            final_guards = attr.guards if attr.guards is not None else class_guards
            final_validate_response = _first_not_none(attr.validate_response, class_validate_response)

            # Derive the action's reverse name: base + suffix. Both an explicit
            # @action(name=...) suffix and the function-name fallback are used
            # verbatim. attr.path is the URL segment, not a name source.
            action_suffix = attr.name if attr.name is not None else unbound_fn.__name__
            action_route_name = f"{base_name}-{action_suffix}" if base_name else action_suffix

            # An explicit @action(name=...) is user-intended, so the route
            # is explicit even when the viewset base name was derived.
            kwargs: dict[str, Any] = {
                "name": action_route_name,
                "_name_explicit": base_name_explicit or attr.name is not None,
                "response_model": attr.response_model,
                "status_code": attr.status_code if attr.status_code is not None else class_status_code,
                "validate_response": final_validate_response,
                "guards": final_guards,
                "auth": final_auth,
                "tags": attr.tags if attr.tags is not None else tags,
                "summary": attr.summary,
                "description": attr.description,
                "include_in_schema": include_in_schema,
                "deprecated": attr.deprecated or deprecated,
            }
            if _router_middleware is not None:
                kwargs["_router_middleware"] = _router_middleware

            routes.append(ClassRoute(http_method, action_path, custom_action_handler, kwargs))

    return routes
