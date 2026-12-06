"""
Registration-time compilation functions.

This module contains functions called once per route at startup.
Moving this out reduces api.py size without impacting runtime performance.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Annotated, Any, get_args, get_origin, get_type_hints

import msgspec

from ..analysis import annotation_globals, resolve_introspection_target
from ..dependencies import (
    compile_dependency,
    decode_body_once,
    dependency_needs_event_loop,
    resolve_dependency,
    resolve_dependency_sync,
    shared_dependencies,
    sync_form,
)
from ..typing import (
    REQUEST_PARAM_NAMES,
    FieldDefinition,
    HandlerMetadata,
    HandlerPattern,
    is_msgspec_struct,
    is_upload_file_type,
    reads_text_value,
    split_param_annotation,
    unwrap_optional,
)
from ..websocket import WebSocket as WebSocketType
from .extractors import _materialize_iterator_default, create_extractor_for_field
from .runtime import extract_path_params

# Positional parameter kinds — resolved ONCE at registration. Injector plans
# store a precomputed bool instead of re-checking inspect.Parameter kinds on
# every request (hot-path rule: no per-field kind checks at request time).
_POSITIONAL_KINDS = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
_VARIABLE_KINDS = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)


def extract_response_metadata(response_type: Any) -> dict[str, Any]:
    """
    Extract serialization metadata from response type annotation.

    Pre-computes field names for QuerySet.values() optimization.
    This method is called once at route registration time, not per-request.

    Args:
        response_type: Type annotation (e.g., list[UserMini], User, dict, etc.)

    Returns:
        Metadata dictionary with optional 'response_field_names' key

    Example:
        meta = extract_response_metadata(list[UserMini])
        # Returns: {"response_field_names": ["id", "username"]}
    """
    metadata = {}

    # Check if response type is list[Struct] for QuerySet optimization
    origin = get_origin(response_type)
    if origin is list:
        args = get_args(response_type)
        if args:
            elem_type = args[0]
            if is_msgspec_struct(elem_type) and not getattr(elem_type, "__is_bolt_serializer__", False):
                # __struct_fields__ includes inherited msgspec fields.
                struct_fields = getattr(elem_type, "__struct_fields__", None)
                if struct_fields:
                    metadata["response_field_names"] = list(struct_fields)

    return metadata


def field_has_upload_file(field: FieldDefinition) -> bool:
    """Check if a field contains UploadFile types (for auto-cleanup detection)."""
    if field.source != "form":
        return False

    # Check if annotation is a struct with UploadFile fields
    annotation = unwrap_optional(field.annotation)
    if is_msgspec_struct(annotation):
        for struct_field in msgspec.structs.fields(annotation):
            if is_upload_file_type(struct_field.type):
                return True
    return False


# The sources whose keys a query, cookie or form struct can get.
_STRUCT_KEY_SOURCES = {"query": ("query",), "cookie": ("cookie",), "form": ("form", "file")}


def _keys_of_other_fields(field: FieldDefinition, fields: list[FieldDefinition]) -> frozenset[str]:
    """Return the keys that the other parameters read from the source of a struct parameter.

    Only a struct that forbids unknown fields needs them: its extractor gets
    the complete query, cookie or form map, and the keys of the other
    parameters are not unknown. For any other field the result is empty.
    """
    sources = _STRUCT_KEY_SOURCES.get(field.source)
    annotation = unwrap_optional(field.annotation)
    if sources is None or not is_msgspec_struct(annotation) or not annotation.__struct_config__.forbid_unknown_fields:
        return frozenset()
    keys: set[str] = set()
    for other in fields:
        if other is field or other.source not in sources:
            continue
        other_type = unwrap_optional(other.annotation)
        if is_msgspec_struct(other_type):
            keys.update(struct_field.encode_name for struct_field in msgspec.structs.fields(other_type))
        else:
            keys.add(other.alias or other.name)
    return frozenset(keys)


def _attach_extractors(fields: list[FieldDefinition]) -> None:
    """Attach the pre-compiled extractor to each field that has one.

    This runs after all fields exist, because the extractor of a struct that
    forbids unknown fields needs the keys of the other fields.
    """
    for field in fields:
        extractor = create_extractor_for_field(field, _keys_of_other_fields(field, fields))
        if extractor is not None:
            # Use object.__setattr__ since FieldDefinition is frozen
            object.__setattr__(field, "extractor", extractor)


def classify_handler_pattern(
    fields: list[FieldDefinition], meta: HandlerMetadata, needs_form_parsing: bool
) -> HandlerPattern:
    """
    Classify handler into a pattern for specialized injector selection.

    This enables optimized fast paths for common handler patterns,
    eliminating unnecessary checks at request time.

    Returns:
        HandlerPattern enum value for specialized injector selection
    """
    # Check field sources once
    sources = {f.source for f in fields}
    has_deps = "dependency" in sources
    has_request = "request" in sources
    has_headers = "header" in sources

    # Get flags from metadata
    has_path = meta["needs_path_params"]
    has_query = meta["needs_query"]
    has_body = meta["needs_body"]
    has_cookies = meta["needs_cookies"]

    # Priority-ordered pattern matching
    if has_deps:
        return HandlerPattern.WITH_DEPS
    if not fields:
        return HandlerPattern.NO_PARAMS
    if has_request or needs_form_parsing:
        return HandlerPattern.FULL

    # Check for simple patterns (no headers/cookies)
    if has_headers or has_cookies:
        return HandlerPattern.FULL

    # Single-source patterns
    if has_body and not has_path and not has_query:
        return HandlerPattern.BODY_ONLY
    if has_path and not has_query and not has_body:
        return HandlerPattern.PATH_ONLY
    if has_query and not has_path and not has_body:
        return HandlerPattern.QUERY_ONLY
    if (has_path or has_query) and not has_body:
        return HandlerPattern.SIMPLE

    return HandlerPattern.FULL


# These sources give text. Rust or msgspec converts the text to the type of the parameter.
_TEXT_SOURCES = frozenset({"path", "query", "header", "cookie", "form"})
# A File() parameter gets an UploadFile, the content, or the file dict from Rust.
_FILE_ITEM_TYPES = (bytes, dict, list, Any, inspect.Parameter.empty)


def _check_field_type(fn: Callable, field: FieldDefinition) -> None:
    """Raise TypeError for a parameter type that Bolt cannot build from its source.

    Without this check the handler gets the text of the request, or the file
    dict, in place of the declared type. A Struct parameter has its own extractor.
    """
    annotation = field.annotation
    inner = unwrap_optional(annotation)
    if field.source in _TEXT_SOURCES:
        if is_msgspec_struct(inner) or reads_text_value(annotation):
            return
        hint = (
            "Bolt converts text to str, int, float, bool, Decimal, UUID, date, datetime, time, timedelta, "
            "an Enum, a Literal, bytes, and to one list, set or tuple of them. "
            "A dict or a list of dicts comes from the JSON body of a POST, PUT or PATCH route."
        )
    elif field.source == "file":
        item = get_args(inner)[0] if get_origin(inner) is list and get_args(inner) else inner
        item = unwrap_optional(item)
        if is_upload_file_type(annotation) or item in _FILE_ITEM_TYPES or get_origin(item) is dict:
            return
        hint = "A File() parameter takes UploadFile, bytes, dict, or a list of one of them."
    else:
        return
    # A dependency takes its parameters from the request too.
    owner = getattr(fn, "__qualname__", None) or type(fn).__qualname__
    raise TypeError(
        f"The {field.source} parameter {field.name!r} of {owner} "
        f"has the type {annotation!r}. Bolt cannot convert a value of the request to this type. {hint}"
    )


def _signature_with_materialized_defaults(
    fn: Callable, sig: inspect.Signature
) -> tuple[inspect.Signature, tuple[str, ...]]:
    """Share one-shot iterator defaults across every route registered for a handler.

    Returns the materialized signature and the parameters whose default changed.
    """
    owner = getattr(fn, "__func__", fn)
    cache_owner = owner
    try:
        cache = cache_owner.__bolt_materialized_defaults__
    except AttributeError:
        cache = None
    if cache is None:
        try:
            cache = {}
            cache_owner.__bolt_materialized_defaults__ = cache
        except (AttributeError, TypeError):
            # Callable instances with __slots__ cannot store attributes. Their
            # Python __call__ function is shared by instances and can own the
            # cache because its signature defaults are shared too.
            cache_owner = type(fn).__call__
            if cache_owner is not None:
                try:
                    cache = cache_owner.__bolt_materialized_defaults__
                except AttributeError:
                    cache = None
                if cache is None:
                    cache = {}
                    try:
                        cache_owner.__bolt_materialized_defaults__ = cache
                    except (AttributeError, TypeError):
                        cache_owner = None
            else:
                cache = {}

    parameters = []
    memo: dict[int, tuple[Any, Any]] = {}
    changed_parameters: list[str] = []
    for parameter in sig.parameters.values():
        original = parameter.default
        if original is inspect.Parameter.empty:
            parameters.append(parameter)
            continue

        cached = cache.get(parameter.name)
        changed = False
        if cached is not None and cached[0] is original:
            materialized = cached[1]
            memo[id(original)] = (original, materialized)
            changed = True
        elif cached is not None and cached[1] is original:
            # A later route of the same handler sees the signature that the
            # first one published, which already holds the materialized value.
            # The callable's own default still holds the one-shot iterator.
            materialized = original
            memo[id(cached[0])] = cached
            changed = True
        else:
            materialized = _materialize_iterator_default(original, _memo=memo)
            if materialized is not original:
                cache[parameter.name] = (original, materialized)
                changed = True
        if changed:
            changed_parameters.append(parameter.name)
        parameters.append(parameter.replace(default=materialized))

    materialized_sig = sig.replace(parameters=parameters)

    # Do not publish an unchanged signature: api.py uses the presence of
    # __signature__ to decide whether static request analysis is trustworthy.
    if changed_parameters:
        if cache_owner is None:
            callable_name = getattr(fn, "__qualname__", None) or type(fn).__qualname__
            raise TypeError(
                f"Cannot cache materialized defaults for callable {callable_name!r}; "
                f"affected parameter(s): {', '.join(changed_parameters)}."
            )
        try:
            owner_sig = inspect.signature(cache_owner)
            defaults_by_name = {parameter.name: parameter.default for parameter in materialized_sig.parameters.values()}
            owner_parameters = [
                parameter.replace(default=defaults_by_name[parameter.name])
                if parameter.name in defaults_by_name
                else parameter
                for parameter in owner_sig.parameters.values()
            ]
            published_sig = owner_sig.replace(parameters=owner_parameters)
            cache_owner.__signature__ = published_sig
        except (AttributeError, TypeError, ValueError) as exc:
            callable_name = getattr(fn, "__qualname__", None) or type(fn).__qualname__
            raise TypeError(
                f"Cannot publish materialized signature for callable {callable_name!r}; "
                f"affected parameter(s): {', '.join(changed_parameters)}."
            ) from exc

    return materialized_sig, tuple(changed_parameters)


def compile_binder(fn: Callable, http_method: str, path: str) -> HandlerMetadata:
    """
    Compile parameter binding metadata for a handler function.

    This function:
    1. Parses function signature and type hints
    2. Creates FieldDefinition for each parameter
    3. Infers parameter sources (path, query, body, etc.)
    4. Validates HTTP method compatibility
    5. Pre-compiles extractors for performance

    Args:
        fn: Handler function
        http_method: HTTP method (GET, POST, etc.)
        path: Route path pattern

    Returns:
        Metadata dictionary for parameter binding

    Raises:
        TypeError: If GET/HEAD/DELETE/OPTIONS handlers have body parameters,
            or a parameter has a type that Bolt cannot build from its source
    """
    sig, materialized_defaults = _signature_with_materialized_defaults(fn, inspect.signature(fn))
    # Get the correct namespace for resolving string annotations (from __future__ import annotations).
    # The wrapper of a class-based view is made in views.py, but its annotations come from the user's module.
    globalns = annotation_globals(fn)
    # Class-callable deps (Depends(Backend(...))) expose __call__ — route get_type_hints through it.
    type_hints = get_type_hints(resolve_introspection_target(fn), globalns=globalns, include_extras=True)

    # Extract path parameters from route pattern
    path_params = extract_path_params(path)

    meta: HandlerMetadata = {
        "sig": sig,
        "fields": [],
        "http_method": http_method,
        "path": path,
        "has_file_uploads": False,  # Default; overridden below if file params exist
        # Static route detection: routes without path params can use O(1) lookup
        "is_static_route": len(path_params) == 0,
    }
    if materialized_defaults:
        # Rust prebinding omits a missing optional argument so that the
        # callable's own default applies. That default is still the one-shot
        # iterator, not the materialized value, so the injector must bind it.
        meta["materialized_defaults"] = materialized_defaults

    # Quick path: single parameter that looks like request
    params = list(sig.parameters.values())
    if len(params) == 1 and params[0].name in REQUEST_PARAM_NAMES:
        meta["mode"] = "request_only"
        return meta

    # Parse each parameter into FieldDefinition
    field_definitions: list[FieldDefinition] = []

    for param in params:
        name = param.name
        if param.kind in _VARIABLE_KINDS:
            # Bolt binds each parameter by its name. Without this check, each request got a 422.
            owner = getattr(fn, "__name__", type(fn).__name__)
            raise TypeError(
                f"Parameter '{param}' of {owner}: Bolt cannot bind a *args or **kwargs parameter. "
                "Declare each parameter by its name."
            )
        annotation = type_hints.get(name, param.annotation)

        # Take the Param or Depends marker out of Annotated[T, ...] or the default. msgspec.Meta stays.
        annotation, explicit_marker, schema_meta = split_param_annotation(annotation, param.default)

        # Create FieldDefinition with inference
        field = FieldDefinition.from_parameter(
            parameter=param,
            annotation=annotation,
            path_params=path_params,
            http_method=http_method,
            explicit_marker=explicit_marker,
            schema_meta=schema_meta,
        )
        _check_field_type(fn, field)

        field_definitions.append(field)

    # Attach pre-compiled extractors to the fields (performance optimization)
    # This allows the injector to call the extractor directly without source checking
    _attach_extractors(field_definitions)

    # HTTP Method Validation: Ensure GET/HEAD/DELETE/OPTIONS don't have body params
    body_fields = [f for f in field_definitions if f.source == "body"]
    if http_method in ("GET", "HEAD", "DELETE", "OPTIONS") and body_fields:
        param_names = [f.name for f in body_fields]
        raise TypeError(
            f"Handler {fn.__name__} for {http_method} {path} cannot have body parameters.\n"
            f"Found body parameters: {param_names}\n"
            f"Solutions:\n"
            f"  1. Change HTTP method to POST/PUT/PATCH\n"
            f"  2. Use Query() marker for query parameters\n"
            f"  3. Use simple types (str, int) which auto-infer as query params"
        )

    # Store FieldDefinition objects directly (Phase 4: completed migration)
    meta["fields"] = field_definitions

    # Detect single body parameter for fast path
    if len(body_fields) == 1:
        body_field = body_fields[0]
        if body_field.is_msgspec_struct:
            meta["body_struct_param"] = body_field.name
            meta["body_struct_type"] = body_field.annotation

    # Response type handling is done in _route_decorator() after priority resolution
    # This keeps compile_binder() focused on parameter binding only

    meta["mode"] = "mixed"

    # Performance: Check if handler needs form/file parsing
    # This allows us to skip expensive form parsing for 95% of endpoints
    needs_form_parsing = any(f.source in ("form", "file") for f in field_definitions)
    meta["needs_form_parsing"] = needs_form_parsing

    # Track if handler has file uploads (for auto-cleanup optimization)
    # Check both direct File() params and Form() structs with UploadFile fields
    meta["has_file_uploads"] = any(f.source == "file" or field_has_upload_file(f) for f in field_definitions)

    # Static analysis: Determine which request components are actually used.
    # These start with typed-param requirements; api.py augments them with
    # AST-detected request.body/query/headers/cookies usage when needed.
    meta["needs_body"] = any(f.source in ("body", "form", "file") for f in field_definitions)
    meta["needs_query"] = any(f.source == "query" for f in field_definitions)
    # Rust reads the Content-Type of a form request from its own header map, so a
    # form route needs no Python headers dict for it.
    meta["needs_headers"] = any(f.source == "header" for f in field_definitions)
    meta["needs_cookies"] = any(f.source == "cookie" for f in field_definitions)
    meta["needs_path_params"] = any(f.source == "path" for f in field_definitions)

    # Classify handler pattern for specialized injector selection
    meta["handler_pattern"] = classify_handler_pattern(field_definitions, meta, needs_form_parsing)

    return meta


def compile_websocket_binder(fn: Callable, path: str) -> HandlerMetadata:
    """
    Compile parameter binding metadata for a WebSocket handler.

    Similar to compile_binder but:
    1. Skips the first parameter if it's a WebSocket type (it's injected separately)
    2. No body/form/file parameters (WebSocket doesn't have request body at connect time)
    3. Supports path, query, header, cookie injection

    Args:
        fn: WebSocket handler function
        path: Route path pattern

    Returns:
        Metadata dictionary for parameter binding
    """
    sig = inspect.signature(fn)
    globalns = annotation_globals(fn)
    type_hints = get_type_hints(fn, globalns=globalns, include_extras=True)

    # Extract path parameters from route pattern
    path_params = extract_path_params(path)

    meta: HandlerMetadata = {
        "sig": sig,
        "fields": [],
        "http_method": "WEBSOCKET",
        "path": path,
        "has_file_uploads": False,  # WebSocket never has file uploads
        "is_static_route": len(path_params) == 0,
    }

    params = list(sig.parameters.values())

    # If no params or just websocket param, return empty fields
    if not params:
        meta["mode"] = "websocket_only"
        meta["needs_body"] = False
        meta["needs_query"] = False
        meta["needs_headers"] = False
        meta["needs_cookies"] = False
        meta["needs_path_params"] = False
        meta["needs_form_parsing"] = False
        meta["handler_pattern"] = HandlerPattern.NO_PARAMS
        return meta

    # Parse each parameter into FieldDefinition, skipping WebSocket param
    field_definitions: list[FieldDefinition] = []

    for param in params:
        name = param.name
        annotation = type_hints.get(name, param.annotation)

        # Unwrap Annotated to get the base type
        base_annotation = annotation
        origin = get_origin(annotation)
        if origin is Annotated:
            args = get_args(annotation)
            base_annotation = args[0] if args else annotation

        # Skip WebSocket parameter - it's injected by Rust
        if base_annotation is WebSocketType or (
            isinstance(base_annotation, type) and issubclass(base_annotation, WebSocketType)
        ):
            continue

        # Also skip if param name is 'websocket' or 'ws' with no annotation
        if name in ("websocket", "ws") and annotation is inspect.Parameter.empty:
            continue

        # Take the Param or Depends marker out of Annotated[T, ...] or the default. msgspec.Meta stays.
        # A WebSocket has no body, so the schema Meta of a struct has no use here.
        annotation, explicit_marker, _schema_meta = split_param_annotation(annotation, param.default)

        # Create FieldDefinition with inference
        # WebSocket doesn't have body, so primitives should default to query
        field = FieldDefinition.from_parameter(
            parameter=param,
            annotation=annotation,
            path_params=path_params,
            http_method="GET",  # Use GET-like inference (no body)
            explicit_marker=explicit_marker,
        )
        _check_field_type(fn, field)

        field_definitions.append(field)

    # Attach pre-compiled extractors to the fields
    _attach_extractors(field_definitions)

    meta["fields"] = field_definitions

    if not field_definitions:
        meta["mode"] = "websocket_only"
        meta["needs_body"] = False
        meta["needs_query"] = False
        meta["needs_headers"] = False
        meta["needs_cookies"] = False
        meta["needs_path_params"] = False
        meta["needs_form_parsing"] = False
        meta["handler_pattern"] = HandlerPattern.NO_PARAMS
        return meta

    meta["mode"] = "mixed"
    meta["needs_form_parsing"] = False  # WebSocket doesn't have form data
    meta["needs_body"] = False  # WebSocket doesn't have body at connect
    meta["needs_query"] = any(f.source == "query" for f in field_definitions)
    meta["needs_headers"] = any(f.source == "header" for f in field_definitions)
    meta["needs_cookies"] = any(f.source == "cookie" for f in field_definitions)
    meta["needs_path_params"] = any(f.source == "path" for f in field_definitions)

    # Classify pattern for injector optimization
    meta["handler_pattern"] = classify_handler_pattern(field_definitions, meta, False)

    return meta


# Pre-allocated constants (zero alloc per request)
_NO_PARAMS: tuple[tuple[()], dict[str, Any]] = ((), {})
_EMPTY_DICT: dict[str, Any] = {}
_EMPTY_FORM_FILES: tuple[dict, dict] = ({}, {})
_UNRESOLVED = object()  # Sentinel for unresolved parallel dependency slots


def _injector_no_params(request: Any) -> tuple[tuple[()], dict[str, Any]]:
    return _NO_PARAMS


def compile_argument_injector(
    meta: HandlerMetadata,
    handler_meta_dict: dict[int, HandlerMetadata],
    compile_binder_fn: Callable,
) -> Callable[[dict[str, Any]], tuple[list[Any], dict[str, Any]]]:
    """
    Compile a specialized argument injector function for a handler.

    This function creates a closure that captures all parameter extraction logic
    at route registration time.

    The compiled injector is stored in meta["injector"] and returns a tuple of
    (args, kwargs) ready for handler invocation.

    Args:
        meta: Handler metadata containing field definitions
        handler_meta_dict: Dictionary of handler metadata for dependency resolution
        compile_binder_fn: Function to compile binder for dependencies

    Returns:
        Injector function that takes request dict and returns (args, kwargs)

    Performance benefits:
        - Pre-compiles all parameter extraction logic
        - Reduces branching with specialized paths for common cases
        - Better CPU cache locality with single inline function
        - Skips unused request data access based on static analysis
        - Uses pre-compiled extractors (eliminates source type checking)
    """
    fields = meta.get("fields", [])
    mode = meta.get("mode", "mixed")
    pattern = meta.get("handler_pattern", HandlerPattern.FULL)

    # Fast path 1: Request-only mode (single request parameter)
    if mode == "request_only":

        def injector_request_only(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
            return ([request], {})

        return injector_request_only

    # Fast path 2: No parameters — return pre-allocated constant (zero alloc per request)
    if not fields or pattern is HandlerPattern.NO_PARAMS:
        return _injector_no_params

    # Fast path 3: Path-only parameters (e.g., GET /users/{id})
    # Uses pre-compiled extractors directly on params_map
    if pattern is HandlerPattern.PATH_ONLY:
        # Pre-compute extractors list for direct access
        extractors = [(f.extractor, f.kind in _POSITIONAL_KINDS, f.name) for f in fields]

        def injector_path_only(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
            params_map = request["params"]
            args: list[Any] = []
            kwargs: dict[str, Any] = {}
            for extractor, positional, name in extractors:
                value = extractor(params_map)
                if positional:
                    args.append(value)
                else:
                    kwargs[name] = value
            return args, kwargs

        return injector_path_only

    # Fast path 4: Query-only parameters (e.g., GET /search?q=...)
    if pattern is HandlerPattern.QUERY_ONLY:
        extractors = [(f.extractor, f.kind in _POSITIONAL_KINDS, f.name) for f in fields]

        def injector_query_only(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
            query_map = request["query"]
            args: list[Any] = []
            kwargs: dict[str, Any] = {}
            for extractor, positional, name in extractors:
                value = extractor(query_map)
                if positional:
                    args.append(value)
                else:
                    kwargs[name] = value
            return args, kwargs

        return injector_query_only

    # Fast path 5: Body-only parameters (e.g., POST with single JSON struct)
    if pattern is HandlerPattern.BODY_ONLY and len(fields) == 1:
        field = fields[0]
        body_extractor = field.extractor
        is_positional = field.kind in _POSITIONAL_KINDS
        field_name = field.name

        if is_positional:

            def injector_body_only_positional(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
                body_bytes = request["body"]
                return ([body_extractor(body_bytes)], {})

            return injector_body_only_positional
        else:

            def injector_body_only_kwarg(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
                body_bytes = request["body"]
                return ([], {field_name: body_extractor(body_bytes)})

            return injector_body_only_kwarg

    # Fast path 6: Simple pattern (path + query, no body/headers/cookies)
    if pattern is HandlerPattern.SIMPLE:
        # Pre-split fields by source at registration time to eliminate per-field
        # string comparisons at request time. Each list contains
        # (extractor, kind, name) tuples — source is implicit from the list.
        _path_fields = [(f.extractor, f.kind in _POSITIONAL_KINDS, f.name) for f in fields if f.source == "path"]
        _query_fields = [(f.extractor, f.kind in _POSITIONAL_KINDS, f.name) for f in fields if f.source == "query"]

        def injector_simple(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
            args: list[Any] = []
            kwargs: dict[str, Any] = {}

            params_map = request["params"]
            for extractor, positional, name in _path_fields:
                value = extractor(params_map)
                if positional:
                    args.append(value)
                else:
                    kwargs[name] = value

            query_map = request["query"]
            for extractor, positional, name in _query_fields:
                value = extractor(query_map)
                if positional:
                    args.append(value)
                else:
                    kwargs[name] = value

            return args, kwargs

        return injector_simple

    # Dependency injection path (async required)
    if pattern is HandlerPattern.WITH_DEPS:
        needs_form = meta.get("needs_form_parsing", False)
        needs_query = meta.get("needs_query", True)
        needs_headers = meta.get("needs_headers", True)
        needs_cookies = meta.get("needs_cookies", True)
        needs_path_params = meta.get("needs_path_params", True)
        has_file_uploads = meta.get("has_file_uploads", False)

        # Pre-build extraction plan at registration time (same approach as full injector).
        _SRC_DEP = -1
        _SRC_REQUEST_D = 0
        _SRC_PATH_D = 1
        _SRC_QUERY_D = 2
        _SRC_HEADER_D = 3
        _SRC_COOKIE_D = 4
        _SRC_FORM_D = 5
        _SRC_FILE_D = 6
        _SRC_BODY_D = 7

        _dep_source_map = {
            "request": _SRC_REQUEST_D,
            "path": _SRC_PATH_D,
            "query": _SRC_QUERY_D,
            "header": _SRC_HEADER_D,
            "cookie": _SRC_COOKIE_D,
            "form": _SRC_FORM_D,
            "file": _SRC_FILE_D,
            "body": _SRC_BODY_D,
            "dependency": _SRC_DEP,
        }

        _dep_plan: list[tuple[int, Any, bool, str, bool, Any]] = []
        http_method = meta["http_method"]
        path = meta["path"]

        # A sync handler uses the sync form of a dependency that has one, for
        # example get_current_user. Its injector then needs no event loop.
        handler_is_sync = not meta.get("is_async", True)

        for f in fields:
            # create_extractor_for_field rejected an unknown source at registration.
            src_id = _dep_source_map[f.source]
            if src_id == _SRC_DEP:
                dependency = f.dependency
                # The extractor slot of a dependency holds its binding for this
                # route, compiled here. A request then does not look it up.
                dep_meta = None
                if dependency is not None:
                    if handler_is_sync:
                        dependency = sync_form(dependency)
                    dep_meta = compile_dependency(
                        dependency.dependency, handler_meta_dict, compile_binder_fn, http_method, path
                    )
                _dep_plan.append((src_id, dep_meta, f.kind in _POSITIONAL_KINDS, f.name, False, dependency))
            elif src_id == _SRC_REQUEST_D:
                _dep_plan.append((src_id, None, f.kind in _POSITIONAL_KINDS, f.name, False, None))
            elif src_id == _SRC_FORM_D:
                needs_files = getattr(f.extractor, "needs_files_map", False)
                _dep_plan.append((src_id, f.extractor, f.kind in _POSITIONAL_KINDS, f.name, needs_files, None))
            else:
                _dep_plan.append((src_id, f.extractor, f.kind in _POSITIONAL_KINDS, f.name, False, None))

        # Pre-compute which dep indices can be parallelized.
        # Only parallelize if there are 2+ async deps (otherwise gather overhead isn't worth it).
        _dep_indices = [i for i, (src_id, *_) in enumerate(_dep_plan) if src_id == _SRC_DEP]
        _async_dep_fns = []
        for idx in _dep_indices:
            dep = _dep_plan[idx][5]  # dependency marker
            # A sync dependency of an async dependency also needs the async injector.
            if dep is not None and dependency_needs_event_loop(
                dep.dependency, handler_meta_dict, compile_binder_fn, http_method, path, sync_handler=handler_is_sync
            ):
                _async_dep_fns.append(idx)
        _can_parallel = len(_async_dep_fns) >= 2
        # The dependencies that run at the same time share the cache of the request.
        # A dependency that two of them need runs first, so each of them reads its value.
        _shared_deps = (
            shared_dependencies([(_dep_plan[idx][5], _dep_plan[idx][1]) for idx in _async_dep_fns])
            if _can_parallel
            else ()
        )

        if not _async_dep_fns:
            # Every dependency is sync, so the injector needs no event loop. A sync
            # handler then keeps sync dispatch and lane dispatch, and an async handler
            # keeps its fast path.
            def injector_with_sync_deps(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
                params_map = request["params"] if needs_path_params else _EMPTY_DICT
                query_map = request["query"] if needs_query else _EMPTY_DICT
                headers_map = request.get("headers", _EMPTY_DICT) if needs_headers else _EMPTY_DICT
                cookies_map = request.get("cookies", _EMPTY_DICT) if needs_cookies else _EMPTY_DICT

                if needs_form:
                    form_map = request.form
                    files_map = request.files
                else:
                    form_map, files_map = _EMPTY_FORM_FILES

                dep_cache: dict[Any, Any] = {}
                args: list[Any] = []
                kwargs: dict[str, Any] = {}

                for src_id, extractor, positional, name, needs_files, dependency in _dep_plan:
                    if src_id == _SRC_DEP:
                        if dependency is None:
                            raise ValueError(f"Depends for parameter {name} requires a callable")
                        value = resolve_dependency_sync(
                            dependency.dependency,
                            dependency,
                            extractor,
                            request,
                            dep_cache,
                            params_map,
                            query_map,
                            headers_map,
                            cookies_map,
                        )
                    elif src_id == _SRC_REQUEST_D:
                        value = request
                    elif src_id == _SRC_PATH_D:
                        value = extractor(params_map)
                    elif src_id == _SRC_QUERY_D:
                        value = extractor(query_map)
                    elif src_id == _SRC_HEADER_D:
                        value = extractor(headers_map)
                    elif src_id == _SRC_COOKIE_D:
                        value = extractor(cookies_map)
                    elif src_id == _SRC_FORM_D:
                        value = extractor(form_map, files_map) if needs_files else extractor(form_map)
                    elif src_id == _SRC_FILE_D:
                        value = extractor(files_map)
                    else:  # _SRC_BODY_D
                        # A dependency with the same body type shares this decode.
                        value = decode_body_once(dep_cache, extractor, request["body"])

                    if positional:
                        args.append(value)
                    else:
                        kwargs[name] = value

                # Track UploadFiles for auto-cleanup (only when handler has file params)
                if has_file_uploads and "_upload_files" in files_map:
                    request.state["_upload_files"] = files_map["_upload_files"]

                return args, kwargs

            return injector_with_sync_deps

        async def injector_with_deps(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
            """Optimized argument injector with dependency support."""
            params_map = request["params"] if needs_path_params else _EMPTY_DICT
            query_map = request["query"] if needs_query else _EMPTY_DICT
            headers_map = request.get("headers", _EMPTY_DICT) if needs_headers else _EMPTY_DICT
            cookies_map = request.get("cookies", _EMPTY_DICT) if needs_cookies else _EMPTY_DICT

            if needs_form:
                form_map = request.form
                files_map = request.files
            else:
                form_map, files_map = _EMPTY_FORM_FILES

            dep_cache: dict[Any, Any] = {}

            # For 2+ async deps, resolve them in parallel via asyncio.gather
            if _can_parallel:
                # Pre-resolve all async deps in parallel
                async def _resolve_one(dependency, dep_meta):
                    return await resolve_dependency(
                        dependency.dependency,
                        dependency,
                        dep_meta,
                        request,
                        dep_cache,
                        params_map,
                        query_map,
                        headers_map,
                        cookies_map,
                    )

                for dependency, dep_meta in _shared_deps:
                    await resolve_dependency(
                        dependency.dependency,
                        dependency,
                        dep_meta,
                        request,
                        dep_cache,
                        params_map,
                        query_map,
                        headers_map,
                        cookies_map,
                    )

                dep_coros = []
                for idx in _async_dep_fns:
                    plan_entry = _dep_plan[idx]
                    dep_coros.append(_resolve_one(plan_entry[5], plan_entry[1]))

                dep_results = await asyncio.gather(*dep_coros)
                # Map results back to plan indices — use a pre-sized list indexed
                # by plan position instead of a dict to avoid per-request dict alloc.
                # Use _UNRESOLVED sentinel (not None) since deps can legitimately return None.
                _parallel_results: list[Any] = [_UNRESOLVED] * len(_dep_plan)
                for idx, result in zip(_async_dep_fns, dep_results, strict=True):
                    _parallel_results[idx] = result
                _has_parallel = True
            else:
                _parallel_results = None
                _has_parallel = False

            args: list[Any] = []
            kwargs: dict[str, Any] = {}

            for plan_idx, (src_id, extractor, positional, name, needs_files, dependency) in enumerate(_dep_plan):
                if src_id == _SRC_DEP:
                    if _has_parallel and _parallel_results[plan_idx] is not _UNRESOLVED:
                        value = _parallel_results[plan_idx]
                    else:
                        if dependency is None:
                            raise ValueError(f"Depends for parameter {name} requires a callable")
                        value = await resolve_dependency(
                            dependency.dependency,
                            dependency,
                            extractor,
                            request,
                            dep_cache,
                            params_map,
                            query_map,
                            headers_map,
                            cookies_map,
                        )
                elif src_id == _SRC_REQUEST_D:
                    value = request
                elif src_id == _SRC_PATH_D:
                    value = extractor(params_map)
                elif src_id == _SRC_QUERY_D:
                    value = extractor(query_map)
                elif src_id == _SRC_HEADER_D:
                    value = extractor(headers_map)
                elif src_id == _SRC_COOKIE_D:
                    value = extractor(cookies_map)
                elif src_id == _SRC_FORM_D:
                    value = extractor(form_map, files_map) if needs_files else extractor(form_map)
                elif src_id == _SRC_FILE_D:
                    value = extractor(files_map)
                else:  # _SRC_BODY_D
                    # A dependency with the same body type shares this decode.
                    value = decode_body_once(dep_cache, extractor, request["body"])

                if positional:
                    args.append(value)
                else:
                    kwargs[name] = value

            # Track UploadFiles for auto-cleanup (only when handler has file params)
            if has_file_uploads and "_upload_files" in files_map:
                request.state["_upload_files"] = files_map["_upload_files"]

            return args, kwargs

        return injector_with_deps

    # Full pattern (form, headers, cookies, or complex combinations)
    # Pre-build field extraction entries at registration time.
    # Each entry captures (source_id, extractor, kind, name, needs_files_map) to avoid
    # per-request string comparisons on field.source.
    needs_form = meta.get("needs_form_parsing", False)
    needs_query = meta.get("needs_query", True)
    needs_headers = meta.get("needs_headers", True)
    needs_cookies = meta.get("needs_cookies", True)
    needs_path_params = meta.get("needs_path_params", True)
    has_file_uploads = meta.get("has_file_uploads", False)

    # Pre-compute source IDs: convert string source to int for faster dispatch
    _SRC_REQUEST = 0
    _SRC_PATH = 1
    _SRC_QUERY = 2
    _SRC_HEADER = 3
    _SRC_COOKIE = 4
    _SRC_FORM = 5
    _SRC_FILE = 6
    _SRC_BODY = 7

    _SOURCE_MAP = {
        "request": _SRC_REQUEST,
        "path": _SRC_PATH,
        "query": _SRC_QUERY,
        "header": _SRC_HEADER,
        "cookie": _SRC_COOKIE,
        "form": _SRC_FORM,
        "file": _SRC_FILE,
        "body": _SRC_BODY,
    }

    # Pre-build extraction plan: (source_id, extractor, positional, name, needs_files)
    _extraction_plan: list[tuple[int, Any, bool, str, bool]] = []

    for f in fields:
        # create_extractor_for_field rejected an unknown source at registration.
        src_id = _SOURCE_MAP[f.source]
        if src_id == _SRC_REQUEST:
            _extraction_plan.append((src_id, None, f.kind in _POSITIONAL_KINDS, f.name, False))
        elif src_id == _SRC_FORM:
            needs_files = getattr(f.extractor, "needs_files_map", False)
            _extraction_plan.append((src_id, f.extractor, f.kind in _POSITIONAL_KINDS, f.name, needs_files))
        else:
            _extraction_plan.append((src_id, f.extractor, f.kind in _POSITIONAL_KINDS, f.name, False))

    def injector_full(request: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
        """Full injector with pre-compiled extraction plan."""
        args: list[Any] = []
        kwargs: dict[str, Any] = {}

        params_map = request["params"] if needs_path_params else _EMPTY_DICT
        query_map = request["query"] if needs_query else _EMPTY_DICT
        headers_map = request.get("headers", _EMPTY_DICT) if needs_headers else _EMPTY_DICT
        cookies_map = request.get("cookies", _EMPTY_DICT) if needs_cookies else _EMPTY_DICT

        if needs_form:
            form_map = request.form
            files_map = request.files
        else:
            form_map, files_map = _EMPTY_FORM_FILES

        # Each body type has one extractor. Parameters of one type share one decode.
        body_obj: Any = None
        body_decoder: Any = None

        for src_id, extractor, positional, name, needs_files in _extraction_plan:
            if src_id == _SRC_REQUEST:
                value = request
            elif src_id == _SRC_PATH:
                value = extractor(params_map)
            elif src_id == _SRC_QUERY:
                value = extractor(query_map)
            elif src_id == _SRC_HEADER:
                value = extractor(headers_map)
            elif src_id == _SRC_COOKIE:
                value = extractor(cookies_map)
            elif src_id == _SRC_FORM:
                value = extractor(form_map, files_map) if needs_files else extractor(form_map)
            elif src_id == _SRC_FILE:
                value = extractor(files_map)
            else:  # _SRC_BODY
                if extractor is not body_decoder:
                    body_obj = extractor(request["body"])
                    body_decoder = extractor
                value = body_obj

            if positional:
                args.append(value)
            else:
                kwargs[name] = value

        # Track UploadFiles for auto-cleanup (only when handler has file params)
        if has_file_uploads and "_upload_files" in files_map:
            request.state["_upload_files"] = files_map["_upload_files"]

        return args, kwargs

    return injector_full
