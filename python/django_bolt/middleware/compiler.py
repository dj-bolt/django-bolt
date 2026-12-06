"""Middleware compilation utilities."""

from __future__ import annotations

import datetime
import decimal
import inspect
import ipaddress
import operator
import uuid
from collections.abc import Callable, Mapping
from typing import Annotated, Any, get_args, get_origin

import msgspec
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

try:
    from django.utils.csp import build_policy
except ImportError:  # Django 5.2 has no django.utils.csp
    build_policy = None

from ..auth.backends import BaseAuthentication, get_default_authentication_classes, www_authenticate_challenge
from ..auth.guards import GUARD_TYPES, get_default_permission_classes, guards_need_user
from ..params import Param
from ..typing import is_msgspec_struct, resolve_type_alias, unwrap_optional

# Type hint constants - MUST match src/type_coercion.rs
TYPE_INT = 1
TYPE_FLOAT = 2
TYPE_BOOL = 3
TYPE_STRING = 4
TYPE_UUID = 5
TYPE_DATETIME = 6
TYPE_DECIMAL = 7
TYPE_DATE = 8
TYPE_TIME = 9


def get_type_hint_id(annotation: Any) -> int:
    """
    Map Python type annotations to Rust type hint IDs.

    These IDs are used by Rust's type_coercion module to convert
    string parameters to typed values before passing to Python.

    Args:
        annotation: Python type annotation (e.g., int, str, uuid.UUID)

    Returns:
        Type hint ID constant (TYPE_INT, TYPE_STRING, etc.)
    """
    # Unwrap Optional[T] or T | None, and a NewType or a type alias
    unwrapped = unwrap_optional(resolve_type_alias(annotation))

    # Handle Annotated[T, ...] - extract the base type T
    if get_origin(unwrapped) is Annotated:
        unwrapped = unwrap_optional(resolve_type_alias(get_args(unwrapped)[0]))

    # Direct type mapping. A generic type such as list[int] is none of these
    # types, so it gets TYPE_STRING: Rust cannot convert it.
    if unwrapped is int:
        return TYPE_INT
    elif unwrapped is float:
        return TYPE_FLOAT
    elif unwrapped is bool:
        return TYPE_BOOL
    elif unwrapped is str:
        return TYPE_STRING
    elif unwrapped is uuid.UUID:
        return TYPE_UUID
    elif unwrapped is datetime.datetime:
        return TYPE_DATETIME
    elif unwrapped is datetime.date:
        return TYPE_DATE
    elif unwrapped is datetime.time:
        return TYPE_TIME
    elif unwrapped is decimal.Decimal:
        return TYPE_DECIMAL
    else:
        # Complex types (structs, dicts, etc.) - keep as string
        return TYPE_STRING


def _compile_guard(guard: Any, method: str, path: str) -> dict[str, Any]:
    """Compile one guard (instance or class) to Rust metadata.

    Guards may be passed as instances (`IsAuthenticated()`) or as bare classes
    (`IsAuthenticated`). Anything that cannot be compiled raises: a guard that
    silently fails to register would leave the route unprotected while looking
    protected in the source.
    """
    instance = guard
    if isinstance(guard, type):
        try:
            instance = guard()
        except TypeError as e:
            raise ImproperlyConfigured(
                f"Guard {guard.__name__} on {method} {path} could not be instantiated: {e}. "
                f"Guards that take arguments must be passed as instances, "
                f"e.g. guards=[{guard.__name__}(...)]."
            ) from e

    # Exact types, not isinstance: a subclass could override to_metadata()
    # and compile to a check it does not make (#392).
    if type(instance) not in GUARD_TYPES:
        raise ImproperlyConfigured(
            f"Guard {type(instance).__name__} on {method} {path} is not a guard. "
            f"A guard is AllowAny, IsAuthenticated, or Requires. Guards run in "
            f"Rust, so a Python class cannot be one. Declare a custom check as "
            f'a named Requires: {type(instance).__name__} = Requires("<claim>", <value>, ...). '
            f"Do a database check in a dependency that raises HTTPException(403)."
        )

    return instance.to_metadata()


# The middleware that Rust runs for a route. @skip_middleware("*") skips each one.
_RUST_MIDDLEWARE = ("cors", "rate_limit", "compression")


def route_auth_backends(auth: list[Any] | None, guards: list[Any] | None = None) -> list[Any]:
    """Return the auth backends that Rust gets for a route, in Rust order.

    The position of a backend in this list is its identity at dispatch. Rust
    reports it as ``auth_backend_index``. Two backends can have the same
    scheme name, so Python must not find a backend by its scheme name.

    ``guards`` is the ``guards`` argument of the route. With no ``auth`` and no
    ``BOLT_AUTHENTICATION_CLASSES``, a route with a guard that needs a user
    gets ``JWTAuthentication()``. Each reader of the backends of a route calls
    this function with the same arguments.
    """
    backends = auth if auth is not None else get_default_authentication_classes(needs_user=guards_need_user(guards))
    # A dropped entry would leave the route with no backend while it looks authenticated.
    for backend in backends:
        if not isinstance(backend, BaseAuthentication):
            raise ImproperlyConfigured(
                f"Auth entry {backend!r} is not an authentication backend. Give an instance, "
                f"for example auth=[JWTAuthentication()] or BOLT_AUTHENTICATION_CLASSES = [JWTAuthentication()]."
            )
    return list(backends)


def compile_middleware_meta(
    handler: Callable,
    method: str,
    path: str,
    global_middleware: list[Any],
    guards: list[Any] | None = None,
    auth: list[Any] | None = None,
) -> dict[str, Any] | None:
    """Compile middleware metadata for a handler, including guards and auth."""
    # Check for handler-specific middleware
    handler_middleware = []
    skip_middleware: set[str] = set()

    if hasattr(handler, "__bolt_middleware__"):
        handler_middleware = handler.__bolt_middleware__

    if hasattr(handler, "__bolt_skip_middleware__"):
        skip_middleware = handler.__bolt_skip_middleware__
        # "*" skips each middleware that Rust runs.
        if "*" in skip_middleware:
            skip_middleware = {*skip_middleware, *_RUST_MIDDLEWARE}

    # Merge global and handler middleware
    all_middleware = []

    # Global middleware first, then handler middleware, each filtered by skip_middleware
    for mw in [*global_middleware, *handler_middleware]:
        mw_dict = middleware_to_dict(mw)
        if mw_dict and mw_dict.get("type") not in skip_middleware:
            all_middleware.append(mw_dict)

    # Compile authentication backends
    backends = route_auth_backends(auth, guards)
    auth_backends = [auth_backend.to_metadata() for auth_backend in backends]

    # Compile guards/permissions
    guard_list = []
    if guards is not None:
        # Per-route guards override
        for guard in guards:
            guard_list.append(_compile_guard(guard, method, path))
    else:
        # Use global default permission classes
        for guard in get_default_permission_classes():
            guard_list.append(_compile_guard(guard, method, path))

    # Only include metadata if something is configured
    # Note: include result even when only skip flags are present so Rust can
    #       honor route-level skips like `compression`.
    if not all_middleware and not auth_backends and not guard_list and not skip_middleware:
        return None

    result = {"method": method, "path": path}

    if all_middleware:
        result["middleware"] = all_middleware

    # Always include skip flags if present (even without middleware/auth/guards)
    if skip_middleware:
        result["skip"] = list(skip_middleware)

    if auth_backends:
        result["auth_backends"] = auth_backends
        # Rust sends this value in each 401 of the route.
        result["www_authenticate"] = www_authenticate_challenge(backends)

    if guard_list:
        result["guards"] = guard_list

    return result


def _header_wire_name(name: str) -> str:
    """Return the HTTP header name that the header extractors look up."""
    return name.lower().replace("_", "-")


def _extract_type_hints_from_field(field: Any, claims: dict[str, tuple[str, int]]) -> None:
    """Record the type hint of each wire key that a field reads.

    Rust converts a value by the key that arrives on the wire. Thus the key is
    the name that the extractor reads: the alias or the name, the msgspec
    encoded name for struct fields, and the lowercase hyphen form for headers.
    ``claims`` maps each wire key to the parameter that declared it and its type hint.

    Raises:
        TypeError: Two parameters read one wire key with different types.
            Rust converts a wire value one time, so one of them would get the wrong type.
    """
    unwrapped = unwrap_optional(field.annotation)
    if is_msgspec_struct(unwrapped):
        entries = [
            (f"{field.name}.{struct_field.name}", struct_field.encode_name, struct_field.type)
            for struct_field in msgspec.structs.fields(unwrapped)
        ]
    else:
        entries = [(field.name, field.alias or field.name, field.annotation)]

    for label, wire_name, annotation in entries:
        key = _header_wire_name(wire_name) if field.source == "header" else wire_name
        type_hint = get_type_hint_id(annotation)
        owner, owner_type_hint = claims.setdefault(key, (label, type_hint))
        if owner_type_hint != type_hint:
            raise TypeError(
                f"Parameters '{owner}' and '{label}' read the same {field.source} key '{key}' "
                f"with different types. Give them the same type or different aliases."
            )


_SEQUENCE_ORIGINS = (list, set, frozenset, tuple)


def _is_sequence_annotation(annotation: Any) -> bool:
    """True for a list, set, frozenset or tuple type, also bare or behind Optional, msgspec.Meta or an alias."""
    inner = unwrap_optional(resolve_type_alias(annotation))
    if get_origin(inner) is Annotated:
        inner = unwrap_optional(resolve_type_alias(get_args(inner)[0]))
    return (get_origin(inner) or inner) in _SEQUENCE_ORIGINS


def _collect_seq_field_names(field: Any, target: set[str]) -> None:
    """Collect wire-side field names whose declared type is a sequence (list/set/tuple/frozenset).

    Rust uses this set to always emit a Python list for those keys, even when the
    form or the query contained only a single occurrence. A repeated query key
    then gives each of its values, not only the last one.
    """
    unwrapped = unwrap_optional(field.annotation)
    if is_msgspec_struct(unwrapped):
        # The struct extractor reads each field by its msgspec encoded name.
        for struct_field in msgspec.structs.fields(unwrapped):
            if _is_sequence_annotation(struct_field.type):
                target.add(struct_field.encode_name)
    elif _is_sequence_annotation(field.annotation):
        target.add(field.alias or field.name)


def _add_file_constraints(param: Param, part_name: str, target: dict[str, dict[str, Any]]) -> None:
    """Record the File() constraints of one multipart part in ``target``, by the part name.

    Rust checks each uploaded file against the constraints of its part name.
    A File() with no constraints adds no entry. Two declarations of one part
    with different constraints raise ImproperlyConfigured, so no constraint is lost.
    """
    constraints: dict[str, Any] = {}
    if param.max_size is not None:
        constraints["max_size"] = param.max_size
    if param.min_size is not None:
        constraints["min_size"] = param.min_size
    if param.allowed_types is not None:
        constraints["allowed_types"] = list(param.allowed_types)
    if param.max_files is not None:
        constraints["max_files"] = param.max_files
    if not constraints:
        return
    existing = target.get(part_name)
    if existing is not None and existing != constraints:
        raise ImproperlyConfigured(
            f"Multipart part {part_name!r} has two File() declarations with different constraints: "
            f"{existing} and {constraints}. Declare the constraints of a part once."
        )
    target[part_name] = constraints


def _collect_struct_file_constraints(field: Any, target: dict[str, dict[str, Any]]) -> None:
    """Record the File() constraints of the upload fields of a form struct.

    The part name of a struct field is its msgspec encoded name. The File()
    marker is in the Annotated type of the field, also behind Optional.
    """
    unwrapped = unwrap_optional(field.annotation)
    if not is_msgspec_struct(unwrapped):
        return
    for struct_field in msgspec.structs.fields(unwrapped):
        annotation = unwrap_optional(struct_field.type)
        if get_origin(annotation) is not Annotated:
            continue
        for extra in get_args(annotation)[1:]:
            if isinstance(extra, Param) and extra.source == "file":
                _add_file_constraints(extra, struct_field.encode_name, target)


def _compile_rust_arg_bindings(handler_meta: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Build a Rust-side argument binding plan for simple non-body handlers.

    The plan is used by Rust to pre-bind handler args/kwargs from request maps,
    allowing Python dispatch to skip injector execution on the no-middleware fast path.

    Supports required AND optional scalar params. Optional params are always
    bound as keywords so a missing value can either be omitted (the handler's
    own default applies) or injected as None (Optional[T] annotation with no
    default). When any optional param exists, ALL params are bound as keywords —
    mixing a skipped keyword with positional args would shift positions.
    """
    # A request_only handler has no fields.
    fields = handler_meta["fields"]
    if not fields:
        return None

    # A materialized one-shot default is not the callable's own default. Rust
    # omits a missing optional keyword so the callable's default applies, which
    # would hand out the exhausted iterator. Let the injector bind the value.
    if handler_meta.get("materialized_defaults"):
        return None

    signature_params = handler_meta["sig"].parameters

    # Validate every field first; bail out entirely on anything unsupported so
    # the Python injector keeps full ownership of the route's semantics.
    for field in fields:
        # Rust omits a missing optional keyword, so the handler's own default applies.
        # A marker default (Query(default=1)) is not in the signature. The injector gives it.
        if field.is_optional and signature_params[field.name].default is not field.default:
            return None
        if field.source not in ("path", "query", "header", "cookie"):
            return None
        if not field.is_simple_type:
            return None
        # Rust gives text. The injector encodes it for a bytes parameter.
        if field.unwrapped_annotation is bytes:
            return None
        if field.origin is not None:
            return None
        if field.kind not in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return None
        # Positional-only optional params can't be keyword-bound → unsupported.
        if field.is_optional and field.kind is inspect.Parameter.POSITIONAL_ONLY:
            return None

    has_optional = any(field.is_optional for field in fields)
    if has_optional and any(field.kind is inspect.Parameter.POSITIONAL_ONLY for field in fields):
        # All-keyword calling convention required, but positional-only params
        # can't participate — fall back to the injector.
        return None

    bindings: list[dict[str, Any]] = []

    for field in fields:
        arg_kind = "keyword" if has_optional or field.kind is inspect.Parameter.KEYWORD_ONLY else "positional"

        if field.source == "header":
            lookup_key = _header_wire_name(field.alias or field.name)
        else:
            lookup_key = field.alias or field.name

        # inject_none: Optional[T] annotation with no signature default — the
        # extractor semantics yield None for a missing value, so Rust must pass
        # None explicitly (omitting the kwarg would raise a TypeError).
        inject_none = field.is_optional and field.default is inspect.Parameter.empty

        bindings.append(
            {
                "source": field.source,
                "lookup_key": lookup_key,
                "arg_name": field.name,
                "arg_kind": arg_kind,
                "required": not field.is_optional,
                "inject_none": inject_none,
            }
        )

    return bindings


def add_optimization_flags_to_metadata(metadata: dict[str, Any] | None, handler_meta: dict[str, Any]) -> dict[str, Any]:
    """
    Add optimization flags to middleware metadata.

    These flags indicate which request components the handler actually needs,
    allowing Rust to skip parsing unused data.

    Also extracts type hints for path, query, header and cookie parameters.
    Rust uses them to convert and validate the values before Python runs.

    Args:
        metadata: Existing middleware metadata dict (or None to create new)
        handler_meta: Handler metadata containing the optimization flags

    Returns:
        Updated metadata dict with optimization flags and the type hints of each source
    """
    if metadata is None:
        # Rust names the route in its registration errors.
        metadata = {"method": handler_meta["http_method"], "path": handler_meta["path"]}

    # Copy optimization flags from handler metadata to middleware metadata.
    # Route registration sets each key. Rust requires each key with its type.
    metadata["needs_body"] = handler_meta["needs_body"]
    metadata["needs_query"] = handler_meta["needs_query"]
    metadata["needs_headers"] = handler_meta["needs_headers"]
    metadata["needs_cookies"] = handler_meta["needs_cookies"]
    metadata["needs_path_params"] = handler_meta["needs_path_params"]
    metadata["is_static_route"] = handler_meta["is_static_route"]
    metadata["needs_form_parsing"] = handler_meta["needs_form_parsing"]
    # Default success status for the bare-bytes response fast path: sync
    # executors may return just the encoded JSON body and Rust rebuilds the
    # (status, JSON meta) envelope from this value.
    metadata["default_status_code"] = handler_meta["default_status_code"]
    # Compile a Rust-side argument binding plan for simple handlers.
    # Rust uses this to pre-bind args/kwargs so Python can skip injector work.
    rust_arg_bindings = _compile_rust_arg_bindings(handler_meta)
    if rust_arg_bindings:
        metadata["rust_arg_bindings"] = rust_arg_bindings

    # Extract type hints for all parameter sources
    # This enables Rust-side type coercion, eliminating Python overhead
    # Format: {"wire_key": type_hint_id, ...}
    # Each source has its own map, so a path, a query and a header parameter
    # with the same name do not clash.
    path_claims: dict[str, tuple[str, int]] = {}
    query_claims: dict[str, tuple[str, int]] = {}
    header_claims: dict[str, tuple[str, int]] = {}
    cookie_claims: dict[str, tuple[str, int]] = {}
    form_claims: dict[str, tuple[str, int]] = {}
    form_seq_fields: set[str] = set()
    query_seq_fields: set[str] = set()
    file_constraints: dict[str, dict[str, Any]] = {}

    # The fields of the dependencies count too. Each field goes into the claim
    # map of its source, so two fields that read one wire key with different
    # types fail here, whatever their Python names.
    for field in (*handler_meta["fields"], *handler_meta["dependency_fields"]):
        if field.source == "path":
            _extract_type_hints_from_field(field, path_claims)

        elif field.source == "query":
            _extract_type_hints_from_field(field, query_claims)
            _collect_seq_field_names(field, query_seq_fields)

        elif field.source == "header":
            _extract_type_hints_from_field(field, header_claims)

        elif field.source == "cookie":
            _extract_type_hints_from_field(field, cookie_claims)

        # Form fields - extract type hints for Rust-side form parsing
        elif field.source == "form":
            _extract_type_hints_from_field(field, form_claims)
            _collect_seq_field_names(field, form_seq_fields)
            _collect_struct_file_constraints(field, file_constraints)

        # File fields - extract constraints for Rust-side validation
        elif field.source == "file":
            # Rust finds the constraints by the name of the multipart part.
            _add_file_constraints(field.param, field.alias or field.name, file_constraints)

    # Rust keeps string values as they are, so leave string keys out of these maps.
    for metadata_key, claims in (
        ("path_types", path_claims),
        ("query_types", query_claims),
        ("header_types", header_claims),
        ("cookie_types", cookie_claims),
    ):
        type_hints = {key: type_hint for key, (_, type_hint) in claims.items() if type_hint != TYPE_STRING}
        if type_hints:
            metadata[metadata_key] = type_hints

    form_type_hints = {key: type_hint for key, (_, type_hint) in form_claims.items()}

    if form_type_hints:
        metadata["form_type_hints"] = form_type_hints

    if form_seq_fields:
        metadata["form_seq_fields"] = sorted(form_seq_fields)

    if query_seq_fields:
        metadata["query_seq_fields"] = sorted(query_seq_fields)

    if file_constraints:
        metadata["file_constraints"] = file_constraints

    # Rust reads each file part up to max_upload_size, then it stops. A
    # File(max_size=...) sets the limit of its own part only. Thus the largest
    # max_size is the limit only when each file part has a max_size. A part in
    # a form struct, or a File() with no max_size, gets BOLT_MAX_UPLOAD_SIZE.
    request_fields = (*handler_meta["fields"], *handler_meta["dependency_fields"])
    file_max_sizes = [field.param.max_size for field in request_fields if field.source == "file"]
    has_form_struct = any(
        field.source == "form" and is_msgspec_struct(unwrap_optional(field.annotation)) for field in request_fields
    )
    if file_max_sizes and None not in file_max_sizes and not has_form_struct:
        metadata["max_upload_size"] = max(file_max_sizes)
    else:
        metadata["max_upload_size"] = read_size_setting("BOLT_MAX_UPLOAD_SIZE", 1024 * 1024)

    # Memory spool threshold - when to spool files to disk (default 1MB)
    metadata["memory_spool_threshold"] = read_size_setting("BOLT_MEMORY_SPOOL_THRESHOLD", 1024 * 1024)

    return metadata


def read_size_setting(name: str, default: int) -> int:
    """
    Read a size setting in bytes, such as `BOLT_MAX_UPLOAD_SIZE`.

    A missing setting gives the default. Rust reads the server settings at
    startup with the same rule.

    Raises:
        ImproperlyConfigured: The setting is not an int of 0 or more. A bool is
            not a size.
    """
    value = getattr(settings, name, default)
    if not isinstance(value, bool):
        try:
            size = operator.index(value)
        except TypeError:
            size = -1  # pragma: no mutate (each negative number fails the check below)
        if size >= 0:
            return size
    raise ImproperlyConfigured(f"{name} must be an int of 0 or more, got {type(value).__name__} {value!r}.")


# The value of django.utils.csp.CSP.NONCE in Django 6.0+.
_CSP_NONCE = "<CSP_NONCE_SENTINEL>"


def _build_policy_without_nonce(config: Mapping[str, Any]) -> str:
    """
    Build a CSP value with the rules of `django.utils.csp.build_policy`.

    Django 5.2 has no `django.utils.csp`, so this copy of the Django 6.0 rules
    builds the value there. It removes `CSP.NONCE`.
    """
    policy = []
    for directive, values in config.items():
        if values in (None, False):
            continue
        if values is True:
            rendered_value = ""
        else:
            if isinstance(values, set):
                values = sorted(values)
            elif not isinstance(values, list | tuple):
                values = [values]
            values = [value for value in values if value != _CSP_NONCE]
            if not values:
                continue
            rendered_value = " ".join(values)
        policy.append(f"{directive} {rendered_value}".rstrip())
    return "; ".join(policy)


def get_static_files_csp() -> str | None:
    """
    Build the Content-Security-Policy value of static and media files from `settings.SECURE_CSP`.

    Django builds the value with `django.utils.csp.build_policy`. A file has no
    nonce, so the policy has no `CSP.NONCE`.

    Returns:
        The header value, or None when SECURE_CSP is missing, None, or gives no directive.

    Raises:
        ImproperlyConfigured: SECURE_CSP is not a dict, or Django cannot build a
            policy from it.
    """
    config = getattr(settings, "SECURE_CSP", None)
    if config is None:
        return None
    if not isinstance(config, Mapping):
        raise ImproperlyConfigured(f"SECURE_CSP must be a dict, got {type(config).__name__} {config!r}.")
    try:
        policy = build_policy(config) if build_policy is not None else _build_policy_without_nonce(config)
    except TypeError as e:
        raise ImproperlyConfigured(f"SECURE_CSP is not valid: {e}") from e
    return policy or None


def get_trusted_proxies() -> list[str]:
    """
    Read and validate `settings.BOLT_TRUSTED_PROXIES`.

    The setting holds the proxies that sit in front of Bolt, as addresses or
    CIDR blocks. Bolt believes `X-Forwarded-For` only from a peer in this list.
    The list is empty by default, so Bolt uses the peer address and ignores
    forwarding headers.

    Returns:
        Normalized CIDR strings, for example `["10.0.0.0/8", "127.0.0.1/32"]`.

    Raises:
        ImproperlyConfigured: The setting is not a list or a tuple, or an entry
            is not an address or a CIDR block.
    """
    configured = getattr(settings, "BOLT_TRUSTED_PROXIES", None)
    if configured is None:
        return []

    # Check the type before the loop reads it. A string iterates one character
    # at a time, a mapping iterates its keys, and anything else raises a bare
    # TypeError from inside the loop. All three are configuration mistakes, and
    # the two that iterate would otherwise produce a silently wrong proxy list.
    if not isinstance(configured, (list, tuple)):
        raise ImproperlyConfigured(
            f"BOLT_TRUSTED_PROXIES must be a list of addresses or CIDR blocks, "
            f"got {type(configured).__name__} {configured!r}."
        )

    normalized = []
    for entry in configured:
        # `ip_network` also accepts an int and turns 10 into 0.0.0.10/32.
        # That is a silently wrong proxy, so accept only strings.
        if not isinstance(entry, str):
            raise ImproperlyConfigured(
                f"BOLT_TRUSTED_PROXIES entry {entry!r} is not an address or CIDR block: "
                f"expected a string, got {type(entry).__name__}."
            )
        try:
            network = ipaddress.ip_network(
                entry,
                strict=False,  # pragma: no mutate (None is also false)
            )
        except (TypeError, ValueError) as e:
            raise ImproperlyConfigured(
                f"BOLT_TRUSTED_PROXIES entry {entry!r} is not an address or CIDR block: {e}"
            ) from e
        # Rust compares addresses with no zone ID, and it rejects an entry with one.
        # Look at the entry: strict=False removes the zone ID when it removes host bits.
        if "%" in entry:
            raise ImproperlyConfigured(
                f"BOLT_TRUSTED_PROXIES entry {entry!r} has an IPv6 zone ID. Give the address without '%<zone>'."
            )
        normalized.append(str(network))
    return normalized


def middleware_to_dict(mw: Any) -> dict[str, Any] | None:
    """
    Convert middleware specification to dictionary for Rust metadata.

    Only dict-based middleware configs (from @cors, @rate_limit decorators)
    need to be converted. Python middleware classes/instances are handled
    entirely in Python and don't need serialization to Rust.

    Args:
        mw: Middleware specification (dict from decorators, or Python class/instance)

    Returns:
        Dict if it's a Rust-handled middleware type (cors, rate_limit), None otherwise
    """
    if isinstance(mw, dict):
        # Dict-based config from decorators like @cors() or @rate_limit()
        # These are the only ones Rust needs to know about
        return mw

    # Python middleware classes/instances are handled in Python
    # They don't need to be serialized to Rust metadata
    return None
