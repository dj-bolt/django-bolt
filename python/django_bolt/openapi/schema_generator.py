from __future__ import annotations

import datetime
import decimal
import enum
import http.client
import inspect
import logging
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import is_dataclass, replace
from types import UnionType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Union, get_args, get_origin, is_typeddict

import msgspec
from django.conf import settings as django_settings

from .._serializer_input import any_serializer
from ..datastructures import UploadFile
from ..pagination import CursorPagination, LimitOffsetPagination, PageNumberPagination, PaginationBase
from ..responses import (
    HTML,
    JSON,
    EventSourceResponse,
    File,
    FileResponse,
    PlainText,
    Redirect,
    StreamingResponse,
)
from ..serialization import split_response_annotation
from ..serializers.base import Serializer
from ..serializers.fields import FieldConfig, _FieldMarker
from ..typing import is_msgspec_struct, is_optional, resolve_type_alias, unwrap_optional
from ..views import _layer
from .diagnostics import (
    OpenAPISchemaError,
    _find_iterator,
    _format_path,
    _is_json_scalar,
    _json_safe_copy,
    find_unsupported_value,
    handler_label,
)
from .django_urls import discover_django_operations, encode_route_path
from .spec import (
    Example,
    OpenAPI,
    OpenAPIHeader,
    OpenAPIMediaType,
    OpenAPIResponse,
    Operation,
    Parameter,
    PathItem,
    Reference,
    ReferenceWithKeywords,
    RequestBody,
    Schema,
    SecurityScheme,
    Tag,
)
from .spec.schema import _DEFAULT_UNSET

if TYPE_CHECKING:
    from ..api import BoltAPI
    from .config import OpenAPIConfig

__all__ = (
    "ComponentNameCollisionError",
    "OpenAPISchemaError",
    "OpenAPIStrictError",
    "SchemaGenerator",
    "installed_file_scope_prefixes",
)

logger = logging.getLogger(__name__)


class OpenAPIStrictError(ValueError):
    """``OpenAPIConfig(strict=True)``: the schema would contain shapes codegen cannot type.

    Raised by ``SchemaGenerator.generate`` with every offender listed at once:
    routes whose success response is an opaque ``{"type": "object"}`` (no return
    annotation / ``response_model``) and components that needed the
    ``module.qualname`` fallback because two types share a short name. An
    ``error_formatter`` without ``error_schema`` is an offender when a route
    has a 422, 401 or 403 response.
    """


# ``response_class`` → (media type, body schema). ``Redirect`` is handled
# separately (3xx, no body). Order matters: subclasses before their bases.
_RESPONSE_CLASS_MEDIA: tuple[tuple[type, str, Schema], ...] = (
    (HTML, "text/html", Schema(type="string")),
    (PlainText, "text/plain", Schema(type="string")),
    (EventSourceResponse, "text/event-stream", Schema(type="string")),
    (StreamingResponse, "application/octet-stream", Schema(type="string", format="binary")),
    (File, "application/octet-stream", Schema(type="string", format="binary")),
    (FileResponse, "application/octet-stream", Schema(type="string", format="binary")),
)

_HTTP_METHOD_FIELDS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


def _canonical_path(path: str) -> str:
    """Return a collision key that ignores a trailing slash."""
    return "/" if path == "/" else path.rstrip("/")


def _merge_slashes(path: str) -> str:
    """Return the path as the server's MergeSlashes middleware gives it."""
    return re.sub(r"/{2,}", "/", path)


def _path_shape(path: str) -> str:
    """Return the path with each parameter name removed, for template collisions.

    OpenAPI forbids two paths with the same shape and different parameter names,
    such as ``/items/{id}`` and ``/items/{slug}``.
    """
    return re.sub(r"\{[^}]+\}", "{}", path)


_ACTIX_PROTECTED = frozenset(b"%/+")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _actix_path(path: str) -> str:
    """Return the path that actix-router matches for a request path.

    actix-web gives its resources ``Url::new(uri)``, whose default quoter
    percent-decodes the path but protects ``%``, ``/`` and ``+``, then reads
    the bytes as lossy UTF-8 (actix-router 0.5.4, url.rs and quoter.rs).
    """
    data = path.encode("utf-8")
    decoded = bytearray()
    index = 0
    while index < len(data):
        byte = data[index]
        if byte == ord("%") and index + 2 < len(data):
            high, low = chr(data[index + 1]), chr(data[index + 2])
            if high in _HEX_DIGITS and low in _HEX_DIGITS:
                value = int(high + low, 16)
                if value not in _ACTIX_PROTECTED:
                    decoded.append(value)
                    index += 3
                    continue
        decoded.append(byte)
        index += 1
    return decoded.decode("utf-8", "replace")


def _path_matcher(path: str) -> re.Pattern[str]:
    """Return the matcher of a path as written.

    ``{name}`` matches one segment, and ``{name:path}`` matches the rest.
    """
    parts: list[str] = []
    for piece in re.split(r"(\{[^}]+\})", path):
        if piece.startswith("{") and piece.endswith("}"):
            _name, _, converter = piece[1:-1].partition(":")
            # matchit's catch-all needs a non-empty remainder: a route that
            # ends in {name:path} does not match the prefix without one.
            parts.append(".+" if converter == "path" else "[^/]+")
        else:
            parts.append(re.escape(piece))
    return re.compile("".join(parts))


def _route_matcher(path: str) -> re.Pattern[str]:
    """Return the matcher of a Bolt HTTP route path, as the router reads it.

    The HTTP router compares the normalized request path.
    """
    return _path_matcher(encode_route_path(path))


def _bolt_owns(matchers: list[re.Pattern[str]], path: str) -> bool:
    """Whether a Bolt route owns ``path``: the exact form or the slash redirect.

    The router looks up the exact request path, then the other slash form for a
    308. It does not collapse the two forms, so ``/items//`` is not ``/items/``.
    """
    if any(matcher.fullmatch(path) for matcher in matchers):
        return True
    if path == "/":
        return False
    alternate = path.rstrip("/") if path.endswith("/") else path + "/"
    return any(matcher.fullmatch(alternate) for matcher in matchers)


def _bolt_route_matchers(api: Any) -> list[re.Pattern[str]]:
    """Return a matcher for each registered HTTP route, hidden ones too.

    A WebSocket route is separate: see ``_websocket_route_matchers``.
    """
    paths = [path for _method, path, _handler_id, _handler in api._routes]
    paths += [path for _method, path, _capsule in api._native_routes]
    return [_route_matcher(path) for path in paths]


def _websocket_route_matchers(api: Any) -> list[re.Pattern[str]]:
    """Return a matcher for each registered WebSocket route.

    A WebSocket route is an Actix resource at the path that was registered.
    Actix matches it against the requoted request path (see ``_actix_path``),
    and a request of another method gets Actix's 405, so an ASGI mount never
    sees that path. The other slash form is not a resource path, so it still
    reaches the mount.
    """
    return [_path_matcher(path) for path, _handler_id, _handler in api._websocket_routes]


# The methods that the Rust router handles: others go to a mount. (TRACE and
# CONNECT are not routable; a Bolt route does not take them.)
_ROUTABLE_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "query"})


def _mcp_owns_path(api: Any, path: str) -> bool:
    """Whether an MCP mount answers ``path``: the exact path or one trailing slash."""
    for definition in getattr(api, "_mcp_mounts", ()):
        mount = str(definition.get("path", ""))
        if not mount:
            continue
        if path == mount or (len(path) == len(mount) + 1 and path.endswith("/") and path.startswith(mount)):
            return True
    return False


def _under_mount(path: str, prefix: str) -> bool:
    """Whether ``path`` belongs to the ASGI mount ``prefix``, by whole segments."""
    normalized = prefix.rstrip("/") or "/"
    if normalized == "/":
        return True
    path = path.rstrip("/") or "/"
    return path == normalized or path.startswith(normalized + "/")


def _without_script_name(url: str, script_name: str | None) -> str:
    """Remove FORCE_SCRIPT_NAME from a STATIC_URL or MEDIA_URL, as the server does."""
    script = (script_name or "").rstrip("/")
    if not script or not url.startswith(script) or not url[len(script) :].startswith("/"):
        return url
    return "/" + url[len(script) :].lstrip("/")


def _file_scope_prefix(url: Any, script_name: str | None) -> str | None:
    """The scope prefix of a file URL, or None when the server would not mount it."""
    if not isinstance(url, str) or not url:
        return None
    url = _without_script_name(url, script_name)
    if not url.startswith("/"):
        return None
    prefix = url.rstrip("/")
    if not prefix or "{" in prefix or "}" in prefix:
        return None
    return prefix


def _static_files_dirs() -> Any:
    """Return STATICFILES_DIRS, materialized once for every reader.

    A one-shot iterator would be consumed by the first reader (this module),
    and the native startup would then install no scope. It is written back as
    a list, so both read the same entries.
    """
    entries = getattr(django_settings, "STATICFILES_DIRS", None) or ()
    try:
        iterator = iter(entries)
    except TypeError:
        # The native startup skips a value that is not a list of directories.
        return ()
    if iterator is not entries:
        return entries
    materialized = list(iterator)
    django_settings.STATICFILES_DIRS = materialized
    return materialized


def _static_files_exist() -> bool:
    """Whether STATIC_ROOT or STATICFILES_DIRS names a directory.

    A malformed setting is skipped, as the native startup skips it: a value
    that is not a path must not stop the server.
    """
    root = getattr(django_settings, "STATIC_ROOT", None)
    if isinstance(root, (str, os.PathLike)) and os.path.isdir(root):
        return True
    for entry in _static_files_dirs():
        if isinstance(entry, (list, tuple)):
            if len(entry) != 2:
                continue
            prefix, directory = entry
            if not isinstance(prefix, str):
                # The native startup rejects a non-string prefix.
                continue
        else:
            directory = entry
        if isinstance(directory, (str, os.PathLike)) and os.path.isdir(directory):
            return True
    return False


def installed_file_scope_prefixes() -> tuple[str, ...]:
    """The static and media scopes that the server registers, as prefixes.

    The rules are those of the Rust startup (src/server.rs): the static scope
    exists when DEBUG is on or a directory exists, and the media scope needs an
    existing MEDIA_ROOT. ``runbolt`` snapshots this at startup on the API, so a
    later filesystem change does not rewrite the routing table. A test client
    can replace the static config, which the schema cannot see.
    """
    script_name = getattr(django_settings, "FORCE_SCRIPT_NAME", None)
    prefixes: list[str] = []

    static_prefix = _file_scope_prefix(getattr(django_settings, "STATIC_URL", None), script_name)
    if static_prefix and (getattr(django_settings, "DEBUG", False) or _static_files_exist()):
        prefixes.append(static_prefix)

    media_root = getattr(django_settings, "MEDIA_ROOT", None)
    media_prefix = _file_scope_prefix(getattr(django_settings, "MEDIA_URL", None), script_name)
    if (
        media_prefix
        and media_root
        and str(media_root)
        and os.path.isabs(str(media_root))
        and os.path.isdir(str(media_root))
    ):
        prefixes.append(media_prefix)

    return tuple(prefixes)


# The response of a handler that returns a plain ``str`` or plain ``bytes``.
_STR_MEDIA: tuple[str, Schema] = ("text/plain", Schema(type="string"))
_BYTES_MEDIA: tuple[str, Schema] = ("application/octet-stream", Schema(type="string", format="binary"))


def _response_class_media(response_class: type | None) -> tuple[str, Schema] | None:
    if response_class is None:
        return None
    for cls, media_type, schema in _RESPONSE_CLASS_MEDIA:
        if issubclass(response_class, cls):
            return media_type, schema
    return None


def _body_schema_type(field: Any) -> Any:
    """The type of a body field for its schema.

    Binding keeps only the struct or the dataclass type of a body. The schema
    also shows the ``msgspec.Meta`` items of its ``Annotated``. (#958)
    """
    if not field.schema_meta:
        return field.annotation
    return Annotated[(field.annotation, *field.schema_meta)]


def _unwrap_annotated(annotation: Any) -> Any:
    """The type behind a ``type`` alias and ``Annotated``, without the metadata."""
    annotation = resolve_type_alias(annotation)
    while get_origin(annotation) is Annotated:
        annotation = resolve_type_alias(annotation.__origin__)
    return annotation


def _struct_origin(annotation: Any) -> type | None:
    """The msgspec.Struct class behind ``annotation`` — itself, or the origin of ``Struct[T]``."""
    if is_msgspec_struct(annotation):
        return annotation
    origin = get_origin(annotation)
    return origin if is_msgspec_struct(origin) else None


def _type_display_name(annotation: Any) -> str:
    """``Page[UserRead]`` for a parametrized struct, ``__name__`` otherwise (msgspec's title)."""
    origin = get_origin(annotation)
    if origin is not None and get_args(annotation):
        args = ", ".join(_type_display_name(a) for a in get_args(annotation))
        return f"{getattr(origin, '__name__', repr(origin))}[{args}]"
    return getattr(annotation, "__name__", None) or repr(annotation)


class _InputComponent:
    """The component key of the request body schema of a serializer.

    A serializer has two schemas if its input and its output have other fields:
    a ``read_only`` field, a field that ``dump()`` leaves out (``write_only``,
    ``exclude``) or a computed field. The response
    schema keeps the name of the class. The request body schema has the name
    ``<class>Input``, or the name of the class if the document has no other
    schema of that class. The attributes are those that the component names read.
    """

    def __init__(self, struct_type: Any) -> None:
        self.struct_type = struct_type
        self.__module__ = _struct_origin(struct_type).__module__
        self.set_name(suffix="Input")

    def set_name(self, *, suffix: str) -> None:
        origin = _struct_origin(self.struct_type)
        display = _type_display_name(self.struct_type)
        self.__name__ = f"{display}{suffix}"
        self.__qualname__ = f"{display.replace(origin.__name__, origin.__qualname__, 1)}{suffix}"


class ComponentNameCollisionError(ValueError):
    """Two distinct types claim the same OpenAPI component name.

    Structs and enums share a single ``#/components/schemas`` namespace keyed by
    ``__name__``. When two different types resolve to the same name, emitting a
    shared ``$ref`` would silently point one of them at the wrong schema, so the
    generator raises this instead. The message is built in ``__init__`` (rather
    than at the raise site) so the colliding types stay introspectable and the
    raise site stays terse.
    """

    def __init__(self, schema_name: str, new_type: type, existing_type: type) -> None:
        self.schema_name = schema_name
        self.new_type = new_type
        self.existing_type = existing_type
        super().__init__(
            f"OpenAPI component name collision: {new_type!r} and {existing_type!r} "
            f"both map to component schema '{schema_name}'. Rename one type so "
            f"each component has a unique name."
        )


def _backend_security_scheme(backend: Any) -> tuple[str, SecurityScheme] | None:
    """The OpenAPI security scheme of an auth backend, with its name in the document.

    The scheme follows the place where Bolt reads the credential. The result
    is None for a backend that Bolt does not know.
    """
    kind = backend.scheme_name
    if kind == "jwt":
        if backend.cookie:
            # Bolt reads the token only from this cookie.
            return "JWTCookieAuth", SecurityScheme(
                type="apiKey", name=backend.cookie, security_scheme_in="cookie", description="A JWT"
            )
        if backend.header.lower() != "authorization":
            # The "bearer" scheme is for the Authorization header only.
            return "JWTHeaderAuth", SecurityScheme(
                type="apiKey", name=backend.header, security_scheme_in="header", description="A JWT"
            )
        return "BearerAuth", SecurityScheme(type="http", scheme="bearer", bearer_format="JWT")
    if kind == "api_key":
        return "ApiKeyAuth", SecurityScheme(type="apiKey", name=backend.header, security_scheme_in="header")
    if kind == "session":
        return "SessionAuth", SecurityScheme(
            type="apiKey", name=django_settings.SESSION_COOKIE_NAME, security_scheme_in="cookie"
        )
    return None


_PATH_PARAM_RE = re.compile(r"{([^{}]+)}")
_EMPTY_SCHEMA = Schema()
# The attributes of Schema that are schema keywords. ``msgspec.Meta`` can set only these.
_SCHEMA_KEYWORD_FIELDS = frozenset(Schema.__dataclass_fields__)

# The sources of a route field that Bolt validates. A value that fails gives a 422.
_PARAMETER_SOURCES = frozenset({"path", "query", "header", "cookie"})
_FORM_SOURCES = frozenset({"form", "file"})


def _is_empty_sequence(value: Any) -> bool:
    """Return True for a default that is an empty JSON array, such as ``()`` or ``frozenset()``."""
    return isinstance(value, (list, tuple, set, frozenset)) and not value


def _extract_path_param_names(path: str) -> list[str]:
    """Return path parameter names declared in a route path (e.g. {pk} → "pk")."""
    return _PATH_PARAM_RE.findall(path)


def _is_tagged_struct_union(arms: list[Any]) -> bool:
    """True when every union arm is a tagged ``msgspec.Struct`` subclass.

    Accepts both raw classes (``typing.Union`` / PEP 604) and
    ``msgspec.inspect.StructType`` wrappers (the inspect-path branch).
    A "tagged" Struct is one whose ``__struct_config__.tag`` is set
    (msgspec resolves ``tag=True`` to the class name at class creation),
    which is the only case where Swagger UI's ``oneOf`` discriminator
    rendering buys us anything over ``anyOf``.
    """
    if not arms:
        return False
    for arm in arms:
        # msgspec.inspect.StructType wraps the actual struct class on .cls
        cls = getattr(arm, "cls", arm)
        if not isinstance(cls, type) or not issubclass(cls, msgspec.Struct):
            return False
        struct_config = getattr(cls, "__struct_config__", None)
        if struct_config is None or getattr(struct_config, "tag", None) is None:
            return False
    return True


# Placeholder values used when synthesising response examples per Struct field.
# Picked to match what Swagger UI would render itself for unspecified examples,
# so users see consistent ``"string"``/``0`` placeholders across all arms.
_PLACEHOLDER_BY_MSGSPEC_TYPE: dict[str, Any] = {
    "IntType": 0,
    "FloatType": 0.0,
    "StrType": "string",
    "BoolType": True,
    "BytesType": "",
    "DateTimeType": "2024-01-01T00:00:00Z",
    "DateType": "2024-01-01",
    "TimeType": "00:00:00",
    "UUIDType": "00000000-0000-0000-0000-000000000000",
    "DecimalType": "0",
    "NoneType": None,
}


def _synthesize_example(field_type: Any, depth: int = 0) -> Any:
    """Build a Swagger-style placeholder value for a ``msgspec.inspect.*Type``.

    Used only for OpenAPI ``examples:`` rendering. Bounded recursion depth
    prevents infinite loops on self-referential Structs.
    """
    if depth > 5:
        return None
    type_name = type(field_type).__name__
    placeholder = _PLACEHOLDER_BY_MSGSPEC_TYPE.get(type_name)
    if placeholder is not None or type_name == "NoneType":
        return placeholder
    if type_name == "StructType":
        return _synthesize_struct_example(field_type.cls, depth + 1)
    if type_name == "ListType":
        item_type = getattr(field_type, "item_type", None)
        return [_synthesize_example(item_type, depth + 1)] if item_type is not None else []
    if type_name == "DictType":
        return {}
    if type_name == "UnionType":
        for arm in field_type.types:
            if type(arm).__name__ != "NoneType":
                return _synthesize_example(arm, depth + 1)
        return None
    if type_name == "LiteralType":
        values = getattr(field_type, "values", None)
        return values[0] if values else None
    if type_name == "EnumType":
        cls = getattr(field_type, "cls", None)
        members = list(cls) if cls is not None else []
        return members[0].value if members else None
    return None


def _synthesize_struct_example(struct_cls: type, depth: int = 0) -> dict[str, Any]:
    """Build a placeholder dict for a tagged ``msgspec.Struct`` subclass.

    Includes the resolved tag field so each example clearly identifies its
    variant — that's the whole point of emitting per-arm examples.
    """
    struct_info = msgspec.inspect.type_info(struct_cls)
    value: dict[str, Any] = {}
    for field in struct_info.fields:
        value[field.encode_name] = _synthesize_example(field.type, depth + 1)
    tag_field = getattr(struct_info, "tag_field", None)
    tag = getattr(struct_info, "tag", None)
    if tag_field and tag is not None:
        value[tag_field] = tag
    return value


def _build_union_examples(response_type: Any) -> dict[str, Example] | None:
    """Emit per-arm examples for a tagged Struct union *single-object* response.

    Returns a mapping ``{tag → Example}`` that Swagger UI renders as an
    example-picker dropdown — one example per branch of the tagged union.
    Only fires for the single-object shape ``Union[A, B, ...]``.

    Explicitly skips ``list[Union[A, B, ...]]`` because a runtime list can
    contain a mix of arms; collapsing it to per-arm dropdowns of
    homogeneous lists ("here are 10 Cats" / "here are 10 Dogs")
    misrepresents the schema. Swagger's default rendering of
    ``items.oneOf`` already produces a heterogeneous example array (one
    of each variant intermixed), which is the truthful representation.

    Returns ``None`` for anything else (untagged unions, primitives,
    nested unions, etc.) so Swagger's default rendering takes over.
    """
    if response_type is None:
        return None
    origin = get_origin(response_type)
    if origin is Annotated:
        response_type = get_args(response_type)[0]
        origin = get_origin(response_type)
    if origin not in (Union, UnionType):
        return None
    arms = [a for a in get_args(response_type) if a is not type(None)]
    if not _is_tagged_struct_union(arms):
        return None
    examples: dict[str, Example] = {}
    for arm in arms:
        struct_info = msgspec.inspect.type_info(arm)
        tag = getattr(struct_info, "tag", None)
        if tag is None:
            continue
        examples[str(tag)] = Example(
            summary=f"{arm.__name__} variant",
            value=_synthesize_struct_example(arm),
        )
    return examples or None


def _checked_schema_default(
    default: Any,
    *,
    handler: Any,
    method: str,
    path: str,
    alias: str,
    source: str,
    attribute: str = "schema.default",
) -> Any:
    """Return a safe schema default or raise a contextual diagnostic."""
    if _is_json_scalar(default):
        return default

    # Inspect before copying: _json_safe_copy materializes iterators, including
    # ones nested inside model and form field defaults. Reject them without
    # advancing any request-facing iterator.
    raw_iterator = _find_iterator(default)
    if raw_iterator is not None:
        default_path = _format_path(raw_iterator[0])
        attribute = attribute if default_path == "$" else f"{attribute}{default_path[1:]}"
        raise OpenAPISchemaError(
            f"OpenAPI generation failed for handler {handler_label(handler)}: "
            f"{method} {path} parameter {alias!r} "
            f"(source={source}, attribute={attribute}) "
            "has a one-shot iterator default that cannot be safely inspected."
        )
    schema_default = _json_safe_copy(default)
    unsupported = find_unsupported_value(schema_default)
    if unsupported is not None:
        default_path, bad_value = unsupported
        attribute = attribute if default_path == "$" else f"{attribute}{default_path[1:]}"
        raise OpenAPISchemaError(
            f"OpenAPI generation failed for handler {handler_label(handler)}: "
            f"{method} {path} parameter {alias!r} "
            f"(source={source}, attribute={attribute}) "
            f"has a value that JSON cannot encode: {type(bad_value).__name__} {bad_value!r}."
        )
    return schema_default


class SchemaGenerator:
    """Generate OpenAPI schema from BoltAPI routes."""

    def __init__(self, api: BoltAPI, config: OpenAPIConfig) -> None:
        """Initialize schema generator.

        Args:
            api: BoltAPI instance to generate schema for.
            config: OpenAPI configuration.
        """
        self.api = api
        self.config = config
        self.schemas: dict[str, Schema] = {}  # Component schemas registry, keyed by final name
        # Component naming is two-pass (matching `msgspec.json.schema_components`):
        # during route processing each struct/enum is registered by *type identity*
        # with a shared, not-yet-named `Reference`; once every component is known,
        # `_finalize_component_names` assigns names — short `__name__` normally,
        # `module.qualname` only for the types whose short names actually collide —
        # and stamps each shared Reference in place. Keying by type (not name)
        # means two same-named types from different modules coexist instead of one
        # silently stealing the other's `$ref`. Dict insertion order is the
        # registration order the name map iterates.
        self._component_ref: dict[type, Reference] = {}
        self._component_schema: dict[type, Schema] = {}
        # True while the schema of a JSON request body is built. That schema has
        # no read_only field and no computed field of a serializer. Each other
        # schema has no field that dump() leaves out.
        self._input_schema = False
        self._input_components: dict[type, _InputComponent] = {}
        # strict mode bookkeeping (see OpenAPIStrictError)
        self._opaque_operations: list[str] = []
        self._qualified_components: list[str] = []
        self._untyped_errors = False
        self._django_problems: set[str] = set()
        self._django_skips: set[str] = set()

    @staticmethod
    def _schema_kwargs(**kwargs: Any) -> dict[str, Any]:
        """Keep only meaningful schema kwargs so unconstrained fields stay unset."""
        return {key: value for key, value in kwargs.items() if value is not None}

    @staticmethod
    def _with_default(schema: Schema | Reference, default: Any) -> Schema | Reference:
        """Attach a default value to either an inline schema or a component reference."""
        if isinstance(schema, Schema):
            return replace(schema, default=default)
        return Schema(all_of=[schema], default=default)

    @classmethod
    def _model_field_schema(cls, schema: Schema | Reference) -> Schema | Reference:
        """The schema of one field of a parameter model or of a form model.

        A query, header, cookie or form value cannot be null, and ``required: false``
        says that the field is optional. Thus ``T | None`` gives the schema of ``T``,
        as it does for a parameter with no model. A ``None`` default goes away with
        the null arm, because it is not valid for ``T``. A union of two types or
        more keeps each arm, as ``_typing_to_schema`` keeps them.
        """
        if not isinstance(schema, Schema) or not schema.any_of:
            return schema
        arms = [arm for arm in schema.any_of if not (isinstance(arm, Schema) and arm.type == "null")]
        if len(arms) != 1 or len(arms) == len(schema.any_of):
            return schema
        # The union schema holds only its arms and the default of the field.
        if replace(schema, any_of=None, default=_DEFAULT_UNSET) != _EMPTY_SCHEMA:
            return schema
        if schema.default is None or schema.default is _DEFAULT_UNSET:
            return arms[0]
        return cls._with_default(arms[0], schema.default)

    def _form_field_schema(
        self,
        annotation: Any,
        marker: Any,
        default: Any,
        *,
        handler: Any,
        method: str,
        path: str,
        alias: str,
        source: str = "form",
    ) -> Schema | Reference:
        """The schema of one form field, with the description and the default of its marker."""
        schema = self._type_to_schema(annotation, null_arm=False)
        if isinstance(schema, Schema) and marker and marker.description:
            schema = replace(schema, description=marker.description)
        if isinstance(schema, Schema) and marker and marker.example is not None:
            schema = replace(schema, examples=[marker.example])
        if default not in (inspect.Parameter.empty, None):
            default = _checked_schema_default(
                default,
                handler=handler,
                method=method,
                path=path,
                alias=alias,
                source=source,
            )
            schema = self._with_default(schema, default)
        return schema

    @classmethod
    def _file_part_schema(cls, schema: Schema | Reference) -> Schema | Reference:
        """The schema of a file part. A file part holds the raw bytes, not base64 text."""
        if not isinstance(schema, Schema):
            return schema
        if schema.content_encoding == "base64":
            return replace(schema, content_encoding=None, format="binary")
        if schema.type == "array" and schema.items is not None:
            return replace(schema, items=cls._file_part_schema(schema.items))
        return schema

    @classmethod
    def _text_value_schema(cls, schema: Schema | Reference) -> Schema | Reference:
        """The schema of a value that the request gives as text.

        A path, query, header, cookie or form value of the type ``bytes`` is the
        UTF-8 bytes of the text. Only a JSON body holds bytes as base64 text.
        """
        if not isinstance(schema, Schema):
            return schema
        changes: dict[str, Any] = {}
        if schema.content_encoding == "base64":
            changes["content_encoding"] = None
        if schema.items is not None:
            changes["items"] = cls._text_value_schema(schema.items)
        for name in ("any_of", "one_of", "all_of", "prefix_items"):
            members = getattr(schema, name)
            if members:
                changes[name] = [cls._text_value_schema(member) for member in members]
        if schema.properties:
            changes["properties"] = {key: cls._text_value_schema(value) for key, value in schema.properties.items()}
        return replace(schema, **changes) if changes else schema

    @staticmethod
    def _enum_values_schema(values: list[Any] | tuple[Any, ...]) -> Schema:
        """Infer the narrowest enum schema that fits the provided values."""
        enum_values = list(values)
        if all(isinstance(v, str) for v in enum_values):
            return Schema(type="string", enum=enum_values)
        if all(isinstance(v, int) for v in enum_values):
            return Schema(type="integer", enum=enum_values)
        return Schema(enum=enum_values)

    @staticmethod
    def _own_docstring(cls: type) -> str | None:
        """Return a class's *own* cleaned docstring, or None when it has none.

        Reads ``__dict__`` directly rather than ``inspect.getdoc`` so a class
        that defines no docstring doesn't inherit its base's (e.g. an
        undocumented Struct would otherwise pick up ``msgspec.Struct``'s
        multi-page base docstring). ``cleandoc`` strips uniform indentation so
        multi-line docstrings render correctly as JSDoc. Matches what
        ``msgspec.json.schema_components`` carries through.
        """
        own_doc = cls.__dict__.get("__doc__")
        if not own_doc:
            return None
        # A dataclass or a NamedTuple with no docstring gets its signature as
        # ``__doc__``, for example ``Point(x, y)``. msgspec skips it too.
        if (is_dataclass(cls) or issubclass(cls, tuple)) and own_doc.startswith(f"{cls.__name__}("):
            return None
        return inspect.cleandoc(own_doc)

    def _enum_schema(self, enum_cls: type, *, register_component: bool) -> Schema | Reference:
        """Promote a named enum to a component (``$ref``) or inline its values.

        Single source for the "promote in body/response contexts, inline in
        query/param contexts" policy shared by the msgspec-inspect enum branch
        and the bare enum-class branch of ``_type_to_schema`` — so the two
        paths can't drift (a missing bare-enum path was exactly bug #246's gap).
        """
        if register_component:
            return self._enum_to_component_schema(enum_cls)
        return self._enum_values_schema([e.value for e in enum_cls])

    def _union_schema(
        self,
        inner_schemas: list[Schema | Reference],
        *,
        has_none: bool,
        tagged: bool,
    ) -> Schema | Reference:
        """Assemble an OpenAPI 3.1 union schema from already-built arm schemas.

        Centralizes the null-encoding + collapse policy shared by the two union
        branches (msgspec-inspect ``UnionType`` and typing ``Union``/PEP 604):

        - ``has_none`` appends a ``{"type": "null"}`` arm — OpenAPI 3.1 expresses
          nullability via ``null`` in the type union, not the legacy 3.0
          ``nullable: true``. Preserving it keeps generated specs round-tripping
          through tooling like openapi-typescript (which would otherwise drop
          the ``| null`` arm).
        - A single remaining arm collapses to itself (no needless wrapper).
        - ``tagged`` selects ``one_of`` (tagged Struct unions → Swagger UI
          per-variant dropdown + 3.1 discriminator semantics) over ``any_of``.
        """
        arms = list(inner_schemas)
        if has_none:
            arms.append(Schema(type="null"))
        if len(arms) == 1:
            return arms[0]
        if tagged:
            return Schema(one_of=arms)
        return Schema(any_of=arms)

    @staticmethod
    def _mapping_schema(value_schema: Schema | Reference | None) -> Schema:
        """``object`` schema for a ``dict[K, V]``/mapping.

        A typed value emits ``additionalProperties: <schema for V>`` (mirroring
        the list item handling and matching ``msgspec.json.schema``); an untyped
        value (bare ``dict`` / ``dict[str, Any]``) keeps
        ``additionalProperties: true`` rather than regressing to a bare
        ``{"type": "object"}``. JSON object keys are always strings, so only V
        is described.
        """
        if value_schema is None:
            return Schema(type="object", additional_properties=True)
        return Schema(type="object", additional_properties=value_schema)

    def _summary_and_description(
        self, handler: Any, summary: str | None, description: str | None
    ) -> tuple[str | None, str | None]:
        """Fill any missing summary/description from the handler's docstring.

        First line → summary, remainder → description, honoring
        ``config.use_handler_docstrings``. Explicit metadata already on
        ``summary``/``description`` is left untouched. Shared by the HTTP and
        WebSocket operation builders.
        """
        if (summary is None or description is None) and self.config.use_handler_docstrings and handler.__doc__:
            doc = inspect.cleandoc(handler.__doc__)
            lines = doc.split("\n", 1)
            if summary is None:
                summary = lines[0]
            if description is None and len(lines) > 1:
                description = lines[1].strip()
        return summary, description

    def _numeric_type_schema(self, type_annotation: Any, schema_type: str) -> Schema:
        """Build a numeric schema from msgspec numeric type metadata."""
        return Schema(
            **self._schema_kwargs(
                type=schema_type,
                minimum=type_annotation.ge,
                exclusive_minimum=type_annotation.gt,
                maximum=type_annotation.le,
                exclusive_maximum=type_annotation.lt,
                multiple_of=type_annotation.multiple_of,
            )
        )

    @staticmethod
    def _apply_json_schema_extra(schema: Schema, extra: dict[str, Any]) -> Schema:
        """Merge a msgspec ``extra_json_schema`` mapping onto a Schema in place.

        ``msgspec.inspect`` collects the *informational* JSON-schema fields of a
        ``Meta(...)`` annotation — ``title``/``description``/``examples`` plus any
        explicit ``extra_json_schema`` — into this dict, keyed by their
        JSON-schema names (the numeric/string *constraints* live on the wrapped
        ``*Type`` instead). Map each key onto the matching Schema dataclass
        attribute, translating camelCase JSON keys (e.g. ``maxLength``) to the
        snake_case field name via the alias map. Keys with no corresponding
        Schema field (e.g. arbitrary ``x-`` extensions) are skipped — the spec
        dataclass cannot represent them. A key that names an attribute but not a
        schema keyword, such as ``reference`` or ``to_schema``, is skipped too.
        Returns the same Schema for chaining.
        """
        alias_map = Schema.field_aliases()  # {json_alias: field_name}
        for key, value in extra.items():
            attr = alias_map.get(key, key)
            if attr in _SCHEMA_KEYWORD_FIELDS:
                setattr(schema, attr, value)
        return schema

    def _with_field_options(self, schema: Schema | Reference, config: FieldConfig) -> Schema | Reference:
        """Add ``description``, ``title``, ``examples`` and ``deprecated`` of ``field()`` to a property schema.

        A component reference keeps the options next to it, in an ``allOf`` wrapper.
        """
        options = self._schema_kwargs(
            description=config.description,
            title=config.title,
            examples=config.examples,
            deprecated=config.deprecated or None,
        )
        if not options:
            return schema
        if isinstance(schema, Schema):
            return replace(schema, **options)
        return Schema(all_of=[schema], **options)

    @staticmethod
    def _field_configs(struct_type: Any) -> dict[str, FieldConfig]:
        """Give the ``field()`` config of each field of a Serializer class, by field name.

        The class keeps one config map for a field with a default and for a required field.
        A struct that is not a Serializer has no config.
        """
        if not (isinstance(struct_type, type) and issubclass(struct_type, Serializer)):
            return {}
        struct_type._ensure_dump_ready()
        return struct_type.__field_configs__

    @staticmethod
    def _field_in_schema(config: FieldConfig | None) -> bool:
        """False for a Serializer field with ``field(include_in_schema=False)``."""
        return config is None or config.include_in_schema

    def _msgspec_field_schema(
        self, field: Any, config: FieldConfig | None = None, *, register_component: bool = False
    ) -> tuple[str, Schema | Reference, bool]:
        """Build a schema and required flag for a msgspec-inspected field.

        ``config`` is the ``field()`` config of a Serializer field, or None.
        """
        field_name = field.encode_name
        field_schema = self._type_to_schema(field.type, register_component=register_component)
        if config is not None:
            field_schema = self._with_field_options(field_schema, config)

        default = field.default
        has_default = default is not msgspec.NODEFAULT
        field_required = field.required

        # Unwrap Serializer field() markers: msgspec stores the _FieldMarker as
        # the default, so field.required is False even when the marker carries
        # only config and no real default.
        if isinstance(default, _FieldMarker):
            if default.config.has_default():
                default = default.config.get_default()
            else:
                has_default = False
                field_required = True

        if has_default:
            field_schema = self._with_default(field_schema, default)
            field_required = False
        elif field.default_factory in (list, dict, set, bytearray):
            # Mutable-default fields carry their default on ``field.default_factory``
            # instead of ``field.default`` — materialize it so the schema gains
            # ``default: []``/``{}``. The whitelist mirrors ``msgspec.json.schema``
            # exactly (``_json_schema.py``): only these four builtin factories are
            # materialized. Immutable factories (``tuple``/``frozenset``) are stored
            # by msgspec as a plain ``field.default`` and so are handled by the
            # ``has_default`` branch above; arbitrary factories (``datetime.now``,
            # a ``lambda``, a class) deliberately get NO default — both because
            # msgspec emits none and because calling them here could embed a
            # non-JSON-encodable object that crashes spec serialization. The
            # _FieldMarker path above never reaches here (markers live on
            # ``field.default``, leaving ``default_factory`` as NODEFAULT).
            field_schema = self._with_default(field_schema, field.default_factory())
            field_required = False

        return field_name, field_schema, field_required

    def _is_excluded(self, path: str) -> bool:
        """True for a route below the docs path or below an ``exclude_paths`` entry.

        An entry matches whole path segments. ``/admin`` matches ``/admin`` and
        ``/admin/users``. It does not match ``/administrators``.
        """
        for prefix in (self.config.path, *self.config.exclude_paths):
            prefix = prefix.rstrip("/")
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False

    def generate(self) -> OpenAPI:
        """Generate complete OpenAPI schema.

        Returns:
            OpenAPI schema object.
        """
        # Each attempt starts clean: a corrected URLconf must not raise with a
        # diagnostic that an earlier call of this instance collected.
        self._django_problems = set()
        self._django_skips = set()
        openapi = self.config.to_openapi_schema()

        # The security schemes of the auth backends, filled by _extract_security calls.
        # The schemes of the config come first: a name of the user keeps its scheme.
        self._user_security_schemes = dict(openapi.components.security_schemes or {})
        self._security_schemes: dict[str, SecurityScheme] = {}

        # Generate path items from routes and collect tags
        paths: dict[str, PathItem] = {}
        collected_tags: set[str] = set()

        # The QUERY method is only representable as a Path Item operation in
        # OpenAPI 3.2.0+. Emitting a `query` operation under the default 3.1.0
        # declaration produces a document that fails strict 3.1 validation
        # ("unevaluatedProperties: false"). Bump the declared version only when
        # a QUERY route is actually present, so non-QUERY APIs keep declaring
        # 3.1.0 for maximum downstream tooling compatibility.
        has_query_operation = False

        # An operationId must be unique in the document. The id of a route is
        # method + function name, so two routes can share one.
        self._operation_ids: set[str] = set()

        # Process HTTP routes
        for method, path, handler_id, handler in self.api._routes:
            # Skip the OpenAPI docs routes (always excluded) and the exclude_paths configuration
            if self._is_excluded(path):
                continue

            # Get handler metadata
            meta = self.api._handler_meta.get(handler_id, {})
            if _layer(meta.get("include_in_schema"), self.api.include_in_schema) is False:
                continue

            if path not in paths:
                paths[path] = PathItem()

            # Create operation
            operation = self._create_operation(
                handler=handler,
                method=method,
                path=path,
                meta=meta,
                handler_id=handler_id,
            )

            # Collect tags from operation
            operation.operation_id = self._unique_operation_id(operation.operation_id)
            if operation.tags:
                collected_tags.update(operation.tags)

            # Add operation to path item
            method_lower = method.lower()
            if method_lower == "query":
                has_query_operation = True
            setattr(paths[path], method_lower, operation)

        # Process WebSocket routes
        for ws_path, handler_id, handler in self.api._websocket_routes:
            # Skip the OpenAPI docs routes (always excluded) and the exclude_paths configuration
            if self._is_excluded(ws_path):
                continue

            # Get handler metadata
            meta = self.api._handler_meta.get(handler_id, {})
            if _layer(meta.get("include_in_schema"), self.api.include_in_schema) is False:
                continue

            if ws_path not in paths:
                paths[ws_path] = PathItem()

            # Create WebSocket operation (as GET with upgrade)
            operation = self._create_websocket_operation(
                handler=handler,
                path=ws_path,
                meta=meta,
                handler_id=handler_id,
            )

            # Collect tags from operation
            operation.operation_id = self._unique_operation_id(operation.operation_id)
            if operation.tags:
                collected_tags.update(operation.tags)

            # Mark path item as WebSocket and add GET operation
            # WebSockets start with HTTP upgrade from GET request
            paths[ws_path].get = operation

            # Add x-websocket extension to mark this as a WebSocket endpoint
            if paths[ws_path].extensions is None:
                paths[ws_path].extensions = {}
            paths[ws_path].extensions["x-websocket"] = True

        # Process Django URL patterns from mounts that opt in to documentation.
        # Bolt routes are already in ``paths``, so a matching method and path
        # keeps the Bolt operation. Trailing slashes do not affect collisions.
        # A routable method is answered by Bolt before the ASGI mounts: its
        # route or its 405 wins. TRACE is not routable, so a mount gets it.
        # Hidden and native routes count, and a template route owns each
        # concrete path that it matches.
        bolt_matchers: list[re.Pattern[str]] = []
        websocket_matchers: list[re.Pattern[str]] = []
        bolt_keys: set[tuple[str, str]] = set()
        # One path shape has one path template, because OpenAPI forbids two
        # templates with the same shape and different parameter names.
        path_by_shape: dict[str, str] = {}
        django_keys: set[tuple[str, str]] = set()
        file_prefixes: tuple[str, ...] = ()
        indexes_ready = False
        # Operations that a more specific opted-in mount should document. They
        # are checked against the final document, whose order is unknown.
        deferred_shadowed: list[tuple[str, str, str, str]] = []

        for mount_prefix, mount_meta in self.api._asgi_mount_openapi.items():
            mount_in_schema = _layer(mount_meta["include_in_schema"], self.api.include_in_schema)
            # A Django mount has no root default of True: only an explicit
            # value (its own or the API's) documents it.
            if mount_in_schema is not True:
                continue
            if not indexes_ready:
                # Only an opted-in mount needs these indexes.
                bolt_matchers = _bolt_route_matchers(self.api)
                websocket_matchers = _websocket_route_matchers(self.api)
                bolt_keys = {
                    (method, _canonical_path(encode_route_path(raw_path)))
                    for raw_path, item in paths.items()
                    for method in _HTTP_METHOD_FIELDS
                    if getattr(item, method, None) is not None
                }
                path_by_shape = {_path_shape(raw_path): raw_path for raw_path in paths}
                # The running server installed its scopes at startup. Without
                # that snapshot (a direct caller), read the settings now.
                file_prefixes = getattr(self.api, "_installed_file_scope_prefixes", None)
                if file_prefixes is None:
                    file_prefixes = installed_file_scope_prefixes()
                indexes_ready = True

            discovered_operations = discover_django_operations(
                prefix=mount_prefix,
                clear_root_path=mount_meta["clear_root_path"],
                config=self.config,
                diagnostics=self._django_problems,
                skipped=self._django_skips,
                urlconf=mount_meta.get("urlconf"),
            )

            for discovered in discovered_operations:
                if self._is_excluded(discovered.path):
                    continue

                method = discovered.method.lower()
                # Django matched a decoded path. The document key is the wire
                # path, so a client that sends it reaches the same view.
                public_path = discovered.wire_path or discovered.path
                # Bolt's matcher uses the router's normalized request-path
                # spelling, while the schema and mount selection retain the
                # registered wire spelling above.
                ownership_path = encode_route_path(public_path)
                # Actix resources (WebSockets, file scopes) match the requoted
                # path instead: see _actix_path.
                actix_path = _actix_path(public_path)
                canonical = _canonical_path(ownership_path)
                if _merge_slashes(public_path) != public_path:
                    # The server merges // before routing, so this pattern can
                    # never see the request that its path describes.
                    self._django_problems.add(
                        "mounted Django operation with a path that the server normalizes: "
                        f"{discovered.method} {discovered.path}"
                    )
                    continue
                if any(actix_path.startswith(prefix + "/") for prefix in file_prefixes):
                    self._django_problems.add(
                        f"mounted Django operation shadowed by a file scope: {discovered.method} {discovered.path}"
                    )
                    continue
                if _bolt_owns(bolt_matchers, ownership_path) and method in _ROUTABLE_METHODS:
                    label = (
                        "shadowed by a Bolt route"
                        if (method, canonical) in bolt_keys
                        else "unreachable behind a Bolt route"
                    )
                    self._django_problems.add(
                        f"mounted Django operation {label}: {discovered.method} {discovered.path}"
                    )
                    continue
                if any(matcher.fullmatch(actix_path) for matcher in websocket_matchers):
                    # The WebSocket resource owns every method at its path,
                    # not only its GET.
                    self._django_problems.add(
                        "mounted Django operation shadowed by a Bolt WebSocket route: "
                        f"{discovered.method} {discovered.path}"
                    )
                    continue
                if _mcp_owns_path(self.api, public_path):
                    self._django_problems.add(
                        f"mounted Django operation served by an MCP mount: {discovered.method} {discovered.path}"
                    )
                    continue
                owner = None
                for mount in self.api._asgi_mount_prefixes:
                    if _under_mount(public_path, mount) and (owner is None or len(mount) > len(owner)):
                        owner = mount
                if owner is not None and owner.rstrip("/") != mount_prefix.rstrip("/"):
                    owner_meta = self.api._asgi_mount_openapi.get(owner)
                    if owner_meta is not None and _layer(owner_meta["include_in_schema"], self.api.include_in_schema):
                        # The more specific mount documents the operation:
                        # check what it publishes before suppressing the report.
                        deferred_shadowed.append((method, public_path, discovered.method, discovered.path))
                        continue
                    self._django_problems.add(
                        "mounted Django operation behind a more specific ASGI mount: "
                        f"{discovered.method} {discovered.path}"
                    )
                    continue
                # Django serves "items" and "items/" as different URLs, so
                # merge those exactly. Bolt's trailing-slash rule is above.
                key = (method, public_path)
                if key in django_keys:
                    self._django_problems.add(
                        f"duplicate mounted Django operation: {discovered.method} {discovered.path}"
                    )
                    continue
                shape = _path_shape(public_path)
                existing_path = path_by_shape.get(shape)
                if existing_path is not None and existing_path != public_path:
                    self._django_problems.add(
                        "mounted Django operation with a conflicting path template: "
                        f"{discovered.method} {discovered.path} (also {existing_path})"
                    )
                    continue
                path_item = paths.get(public_path)
                if path_item is not None and getattr(path_item, method, None) is not None:
                    # A WebSocket GET is handled above. Keep any other Bolt
                    # operation of the path (its parameters and responses).
                    self._django_problems.add(
                        f"mounted Django operation shadowed by a Bolt route: {discovered.method} {discovered.path}"
                    )
                    continue

                django_keys.add(key)
                operation_id = discovered.operation.operation_id or f"{method}_{canonical.strip('/')}"
                discovered.operation.operation_id = self._unique_operation_id(operation_id)
                path_by_shape.setdefault(shape, public_path)
                if path_item is None:
                    path_item = paths[public_path] = PathItem()
                setattr(path_item, method, discovered.operation)
                if discovered.operation.tags:
                    collected_tags.update(discovered.operation.tags)

        openapi.paths = paths

        for method, public_path, reported_method, reported_path in deferred_shadowed:
            path_item = paths.get(public_path)
            if path_item is None or getattr(path_item, method, None) is None:
                # The more specific mount opted in, but it did not publish the
                # operation: the drop is a real contradiction after all.
                self._django_problems.add(
                    f"mounted Django operation behind a more specific ASGI mount: {reported_method} {reported_path}"
                )

        if has_query_operation:
            openapi.openapi = "3.2.0"

        # Auto-register security schemes from auth backends used on routes
        self._register_security_schemes(openapi)

        # Assign final component names now that every component type is known,
        # then expose the populated registry. Names are decided before this point
        # only as type-keyed placeholders, so this is what actually fills
        # self.schemas and stamps the shared `$ref`s.
        self._finalize_component_names()
        if self.schemas:
            openapi.components.schemas = self.schemas

        # Collect and merge tags
        openapi.tags = self._collect_tags(collected_tags)

        if self.config.strict and (
            self._opaque_operations or self._qualified_components or self._untyped_errors or self._django_problems
        ):
            problems = []
            if self._opaque_operations:
                problems.append(
                    "routes with an untyped JSON response (add a return annotation or response_model): "
                    + ", ".join(self._opaque_operations)
                )
            if self._qualified_components:
                problems.append(
                    "component names that fell back to module.qualname because two types share a "
                    "short name (rename one): " + ", ".join(self._qualified_components)
                )
            if self._untyped_errors:
                formatter = self.api._error_formatter
                name = getattr(formatter, "__name__", type(formatter).__name__)
                problems.append(
                    f"the error_formatter {name} has no error_schema, so the error responses have no body "
                    "schema (decorate the formatter with error_schema)"
                )
            problems.extend(sorted(self._django_problems))
            raise OpenAPIStrictError("OpenAPI strict mode: " + "; ".join(problems))

        # Unsupported Django patterns are best effort: strict mode does not
        # raise for them, but the reason for a missing endpoint stays in the
        # debug log. Strict mode raised above for the contradictions.
        for message in sorted(self._django_problems | self._django_skips):
            logger.debug("OpenAPI: %s", message)
        if self._django_skips:
            # The document says what it left out, so the inventory is not
            # silently incomplete.
            openapi.extensions = {
                **(openapi.extensions or {}),
                "django-openapi-skipped": sorted(self._django_skips),
            }

        return openapi

    def _unique_operation_id(self, operation_id: str) -> str:
        """Return operation_id, or operation_id with a numeric suffix when it is taken."""
        candidate = operation_id
        number = 1
        while candidate in self._operation_ids:
            number += 1
            candidate = f"{operation_id}_{number}"
        self._operation_ids.add(candidate)
        return candidate

    def _create_operation(
        self,
        handler: Any,
        method: str,
        path: str,
        meta: dict[str, Any],
        handler_id: int,
    ) -> Operation:
        """Create OpenAPI Operation for a route handler.

        Args:
            handler: Handler function.
            method: HTTP method.
            path: Route path.
            meta: Handler metadata from BoltAPI.
            handler_id: Handler ID.

        Returns:
            Operation object.
        """
        # Prefer explicit metadata over docstring extraction
        summary = meta.get("openapi_summary")
        description = meta.get("openapi_description")
        summary, description = self._summary_and_description(handler, summary, description)

        # Extract parameters
        parameters = self._extract_parameters(meta, path, handler=handler)
        pagination_class = getattr(handler, "__pagination_class__", None)
        if pagination_class is not None:
            # A parameter of the handler with the same name stays. A query name is documented one time.
            documented = {(parameter.param_in, parameter.name) for parameter in parameters}
            parameters.extend(
                parameter
                for parameter in self._pagination_parameters(pagination_class)
                if (parameter.param_in, parameter.name) not in documented
            )

        # Extract request body
        request_body = self._extract_request_body(meta, handler=handler, method=method, path=path)

        # Extract responses (pass handler_id for auth error responses)
        responses = self._extract_responses(meta, handler_id, method=method, path=path)

        # Extract security requirements
        security = self._extract_security(handler_id)
        if self.config.include_error_responses:
            self._add_auth_error_responses(responses, handler_id)

        # Prefer explicit tags over auto-extracted tags
        tags = meta.get("openapi_tags")
        if tags is None:
            # Fallback to auto-extraction from handler module or class name
            tags = self._extract_tags(handler)

        operation = Operation(
            summary=summary,
            description=description,
            parameters=parameters or None,
            request_body=request_body,
            responses=responses,
            security=security,
            tags=tags,
            operation_id=f"{method.lower()}_{handler.__name__}",
            deprecated=bool(meta.get("openapi_deprecated")),
        )

        return operation

    def _create_websocket_operation(
        self,
        handler: Any,
        path: str,
        meta: dict[str, Any],
        handler_id: int,
    ) -> Operation:
        """Create OpenAPI Operation for a WebSocket handler.

        WebSocket connections start as HTTP GET requests with an Upgrade header.
        This method creates an OpenAPI operation that documents the WebSocket endpoint.

        Args:
            handler: Handler function.
            path: Route path.
            meta: Handler metadata from BoltAPI.
            handler_id: Handler ID.

        Returns:
            Operation object for WebSocket endpoint.
        """
        # Prefer explicit metadata over docstring extraction
        summary = meta.get("openapi_summary")
        description = meta.get("openapi_description")
        summary, description = self._summary_and_description(handler, summary, description)

        # Add WebSocket indicator to summary/description
        if summary and not summary.lower().startswith("websocket"):
            summary = f"WebSocket: {summary}"
        elif not summary:
            summary = "WebSocket Connection"

        if description:
            description = (
                f"**WebSocket Endpoint**\n\n{description}\n\n"
                "This endpoint establishes a WebSocket connection. Use `ws://` or `wss://` protocol."
            )
        else:
            description = (
                "**WebSocket Endpoint**\n\n"
                "Establishes a WebSocket connection for real-time bidirectional communication.\n\n"
                "Use `ws://` or `wss://` protocol to connect."
            )

        # Extract parameters (path params, query params, headers, cookies)
        # Skip body/form/file parameters as WebSocket doesn't use request body
        parameters = self._extract_parameters(meta, path, handler=handler)

        # Add required WebSocket upgrade headers as parameters
        upgrade_headers = [
            Parameter(
                name="Upgrade",
                param_in="header",
                required=True,
                schema=Schema(type="string", enum=["websocket"]),
                description="Must be 'websocket' to upgrade the connection",
            ),
            Parameter(
                name="Connection",
                param_in="header",
                required=True,
                schema=Schema(type="string", enum=["Upgrade"]),
                description="Must be 'Upgrade' to upgrade the connection",
            ),
        ]
        parameters.extend(upgrade_headers)

        # WebSocket endpoints don't have traditional HTTP responses
        # Document the 101 Switching Protocols response.
        # Per OpenAPI 3.1 the Header Object MUST NOT specify `name` or
        # `in` — both are derived from the `headers` map key + the
        # implicit `header` location — so use `OpenAPIHeader` (which
        # excludes those fields on serialization) rather than
        # `Parameter`. Validators reject the latter.
        responses = {
            "101": OpenAPIResponse(
                description="Switching Protocols - WebSocket connection established",
                headers={
                    "Upgrade": OpenAPIHeader(
                        schema=Schema(type="string", enum=["websocket"]),
                    ),
                    "Connection": OpenAPIHeader(
                        schema=Schema(type="string", enum=["Upgrade"]),
                    ),
                },
            ),
            "400": OpenAPIResponse(
                description="Bad Request - Invalid WebSocket upgrade request",
            ),
            "403": OpenAPIResponse(
                description="Forbidden - Authentication or authorization failed",
            ),
        }

        # Extract security requirements
        security = self._extract_security(handler_id)

        # Use explicit tags as given. Otherwise use only the "WebSocket" tag.
        # A second auto-extracted tag makes renderers show the operation twice.
        tags = meta.get("openapi_tags")
        if tags is None:
            tags = ["WebSocket"]

        operation = Operation(
            summary=summary,
            description=description,
            parameters=parameters or None,
            request_body=None,  # WebSocket doesn't use HTTP request body
            responses=responses,
            security=security,
            tags=tags,
            operation_id=f"websocket_{handler.__name__}",
        )

        return operation

    @staticmethod
    def _pagination_parameters(pagination_class: type[PaginationBase]) -> list[Parameter]:
        """Return the query parameters that ``pagination_class`` reads.

        The schemas use the attributes of the class. A value out of range does not
        give an error. The pagination uses its default or its limit in place of it.
        """
        max_page_size = pagination_class.max_page_size
        page_size = Schema(
            type="integer",
            minimum=1,
            maximum=max_page_size,
            default=min(pagination_class.page_size, max_page_size),
        )

        def query(name: str, schema: Schema, description: str) -> Parameter:
            return Parameter(name=name, param_in="query", required=False, schema=schema, description=description)

        if issubclass(pagination_class, LimitOffsetPagination):
            return [
                query("limit", page_size, "Maximum number of items to return."),
                query("offset", Schema(type="integer", minimum=0, default=0), "Number of items to skip."),
            ]
        parameters = []
        if issubclass(pagination_class, PageNumberPagination):
            parameters.append(query("page", Schema(type="integer", minimum=1, default=1), "Page number."))
        elif issubclass(pagination_class, CursorPagination):
            parameters.append(
                query(
                    "cursor", Schema(type="string"), "The next_cursor of the previous page. Omit it for the first page."
                )
            )
        if pagination_class.page_size_query_param:
            parameters.append(query(pagination_class.page_size_query_param, page_size, "Number of items on a page."))
        return parameters

    @staticmethod
    def _route_fields(meta: dict[str, Any]) -> list[Any]:
        """The fields of the handler, then the request data fields of its dependencies.

        The parameter extraction documents each location and name one time.
        """
        return [*meta.get("fields", []), *meta.get("dependency_fields", ())]

    def _extract_parameters(self, meta: dict[str, Any], path: str, *, handler: Any) -> list[Parameter]:
        """Extract OpenAPI parameters from handler metadata.

        Args:
            meta: Handler metadata.
            path: Route path.
            handler: Route handler function.

        Returns:
            List of Parameter objects.
        """
        parameters: list[Parameter] = []
        # Two dependencies can read the same header or query parameter.
        documented: set[tuple[str, str]] = set()

        for field in self._route_fields(meta):
            # Access FieldDefinition attributes directly
            source = field.source
            name = field.name
            alias = field.alias or name
            if source == "header":
                # Bolt reads the x_request_id parameter from the x-request-id header.
                alias = alias.replace("_", "-")
            annotation = field.annotation
            default = field.default

            # Skip request, body, form, file, and dependency parameters
            if source in ("request", "body", "form", "file", "dependency"):
                continue

            # Map source to OpenAPI parameter location
            param_in = {
                "path": "path",
                "query": "query",
                "header": "header",
                "cookie": "cookie",
            }.get(source)

            if not param_in or (param_in, alias) in documented:
                continue
            documented.add((param_in, alias))

            # Determine if required
            required = (
                param_in == "path"  # Path params always required
                or (default == inspect.Parameter.empty and not is_optional(annotation))
            )

            # A query, header or cookie model is one parameter for each field.
            if is_msgspec_struct(annotation):
                struct_info = msgspec.inspect.type_info(annotation)
                field_configs = self._field_configs(annotation)
                for struct_field in struct_info.fields:
                    field_config = field_configs.get(struct_field.name)
                    if not self._field_in_schema(field_config):
                        continue
                    field_name, field_schema, field_required = self._msgspec_field_schema(struct_field, field_config)
                    # Remove the null arm first, so that the array rule below sees the array of `list | None`.
                    field_schema = self._model_field_schema(self._text_value_schema(field_schema))
                    if (
                        isinstance(field_schema, Schema)
                        and field_schema.default is not _DEFAULT_UNSET
                        and field_schema.default is not None
                    ):
                        field_schema = replace(
                            field_schema,
                            default=_checked_schema_default(
                                field_schema.default,
                                handler=handler,
                                method=meta.get("http_method", "UNKNOWN"),
                                path=path,
                                alias=field_name,
                                source=param_in,
                            ),
                        )
                    if source == "header":
                        # Bolt reads the x_request_id field from the x-request-id header.
                        field_name = field_name.lower().replace("_", "-")
                    if source != "query" and isinstance(field_schema, Schema) and field_schema.type == "array":
                        # A header or a cookie gives one value, so its array holds exactly one item.
                        # An empty default must stay valid for the schema, so it sets no minimum.
                        min_items = None if _is_empty_sequence(field_schema.default) else 1
                        field_schema = replace(field_schema, min_items=min_items, max_items=1)
                    parameters.append(
                        Parameter(
                            name=field_name,
                            param_in=param_in,
                            required=field_required,
                            schema=field_schema,
                            description=f"Parameter {field_name}",
                        )
                    )
                continue

            # Get schema for parameter type
            schema = self._text_value_schema(self._type_to_schema(annotation, null_arm=False))
            # A path, a header or a cookie gives one value, so its array holds exactly one item.
            if param_in != "query" and isinstance(schema, Schema) and schema.type == "array":
                # An empty default must stay valid for the schema, so it sets no minimum.
                schema = replace(schema, min_items=None if _is_empty_sequence(default) else 1, max_items=1)
            if default not in (inspect.Parameter.empty, None):
                schema_default = _checked_schema_default(
                    default,
                    handler=handler,
                    method=meta.get("http_method", "UNKNOWN"),
                    path=path,
                    alias=alias,
                    source=source,
                )
                schema = replace(schema, default=schema_default)

            marker = field.param
            parameter = Parameter(
                name=alias,
                param_in=param_in,
                required=required,
                schema=schema,
                description=marker.description if marker and marker.description else f"Parameter {alias}",
                deprecated=bool(marker and marker.deprecated),
                example=marker.example if marker else None,
            )
            parameters.append(parameter)

        # Every path parameter declared in the route URL must appear in the
        # OpenAPI spec, even when the handler resolves it indirectly (e.g.
        # ViewSet mixins read {pk} from self.request.params instead of binding
        # it as a function argument). Handlers that declare the parameter
        # explicitly already produced a typed entry above; the URL-declared
        # ones fill in the rest with the OpenAPI-default string type.
        bound_path_names = {p.name for p in parameters if p.param_in == "path"}
        for param_name in _extract_path_param_names(path):
            if param_name in bound_path_names:
                continue
            parameters.append(
                Parameter(
                    name=param_name,
                    param_in="path",
                    required=True,
                    schema=Schema(type="string"),
                    description=f"Parameter {param_name}",
                )
            )
            bound_path_names.add(param_name)

        return parameters

    def _extract_request_body(
        self, meta: dict[str, Any], *, handler: Any, method: str, path: str
    ) -> RequestBody | None:
        """Extract OpenAPI RequestBody from handler metadata.

        Args:
            meta: Handler metadata.

        Returns:
            RequestBody object or None.
        """
        body_param = meta.get("body_struct_param")
        body_type = meta.get("body_struct_type")
        fields = self._route_fields(meta)
        # The Body() marker of the handler gives the description and the example.
        body_field = next((f for f in fields if f.source == "body"), None)
        marker = body_field.param if body_field is not None else None

        if body_field is not None and body_field.embed:
            return self._embedded_request_body(body_field)

        dependency_body = None
        if not body_param or not body_type:
            # A dependency can read the JSON body.
            dependency_body = next(
                (f for f in meta.get("dependency_fields", ()) if f.source == "body" and f.is_msgspec_struct), None
            )
            if dependency_body is not None:
                body_param, body_type = dependency_body.name, dependency_body.annotation

        body_required = True
        if not body_param or not body_type:
            # A JSON body that is not a struct, such as a list of structs with Body().
            body_field = next((f for f in fields if f.source == "body"), None)
            if body_field is not None:
                body_param, body_type, body_required = body_field.name, body_field.annotation, body_field.is_required

        if not body_param or not body_type:
            # A JSON body of another type, such as a dict.
            plain_body = next((f for f in fields if f.source == "body"), None)
            if plain_body is not None:
                body_param, body_type = plain_body.name, plain_body.annotation

        if not body_param or not body_type:
            # Check for form/file fields
            form_fields = [f for f in fields if f.source in ("form", "file")]

            if form_fields:
                # Multipart form data
                properties: dict[str, Schema | Reference] = {}
                required: list[str] = []
                for field in form_fields:
                    name = field.alias or field.name
                    annotation = field.annotation
                    default = field.default

                    # Form fields annotated with a Struct/Serializer are flattened:
                    # the runtime form extractor reads each struct field as a
                    # top-level form key, so the schema must mirror that shape.
                    # Use msgspec.structs.fields (raw Python types) rather than
                    # msgspec.inspect.type_info (CustomType-wrapped) so the
                    # UploadFile branch in _type_to_schema fires for file fields.
                    unwrapped = unwrap_optional(annotation)
                    if is_msgspec_struct(unwrapped):
                        field_configs = self._field_configs(unwrapped)
                        for struct_field in msgspec.structs.fields(unwrapped):
                            field_config = field_configs.get(struct_field.name)
                            if not self._field_in_schema(field_config):
                                continue
                            sub_name, sub_schema, sub_required = self._msgspec_field_schema(
                                struct_field, field_config, register_component=False
                            )
                            if (
                                isinstance(sub_schema, Schema)
                                and sub_schema.default is not _DEFAULT_UNSET
                                and sub_schema.default is not None
                            ):
                                sub_schema = replace(
                                    sub_schema,
                                    default=_checked_schema_default(
                                        sub_schema.default,
                                        handler=handler,
                                        method=method,
                                        path=path,
                                        alias=sub_name,
                                        source=field.source,
                                    ),
                                )
                            properties[sub_name] = self._model_field_schema(self._text_value_schema(sub_schema))
                            if sub_required:
                                required.append(sub_name)
                        continue

                    field_schema = self._form_field_schema(
                        annotation,
                        field.param,
                        default,
                        handler=handler,
                        method=method,
                        path=path,
                        alias=name,
                        source=field.source,
                    )
                    if field.source == "file":
                        field_schema = self._file_part_schema(field_schema)
                    else:
                        field_schema = self._text_value_schema(field_schema)
                    properties[name] = field_schema
                    if default == inspect.Parameter.empty and not is_optional(annotation):
                        required.append(name)

                schema = Schema(
                    type="object",
                    properties=properties,
                    required=required or None,
                )

                content = {"multipart/form-data": OpenAPIMediaType(schema=schema)}
                # A urlencoded body cannot hold a file.
                if not meta.get("has_file_uploads"):
                    content["application/x-www-form-urlencoded"] = OpenAPIMediaType(schema=schema)

                return RequestBody(description="Form data", content=content, required=bool(required))

            return None

        # JSON request body
        schema_field = body_field if body_field is not None and body_field.name == body_param else dependency_body
        if schema_field is not None and schema_field.annotation is body_type:
            body_type = _body_schema_type(schema_field)
        self._input_schema = True
        try:
            schema = self._type_to_schema(body_type, register_component=True)
        finally:
            self._input_schema = False
        if body_field is None or body_field.name != body_param:
            # The body comes from a dependency or from a ViewSet action.
            marker = None

        return RequestBody(
            description=marker.description if marker and marker.description else f"Request body for {body_param}",
            content={
                "application/json": OpenAPIMediaType(schema=schema, example=marker.example if marker else None),
            },
            required=body_required,
        )

    def _embedded_request_body(self, field: Any) -> RequestBody:
        """The request body of a ``Body(embed=True)`` parameter: a JSON object with the value at one key."""
        marker = field.param
        key = field.alias or field.name
        schema = self._type_to_schema(_body_schema_type(field), register_component=True)
        has_default = field.default is not inspect.Parameter.empty
        if has_default and field.default is not None:
            schema = self._with_default(schema, field.default)
        required = not has_default and not is_optional(field.annotation)
        wrapper = Schema(type="object", properties={key: schema}, required=[key] if required else None)
        example = {key: marker.example} if marker.example is not None else None
        return RequestBody(
            description=marker.description or f"Request body for {field.name}",
            content={"application/json": OpenAPIMediaType(schema=wrapper, example=example)},
            required=required,
        )

    def _response_class_content(self, classes: tuple[type, ...], body_type: Any) -> dict[str, OpenAPIMediaType] | None:
        """Return the content of a response type that names response classes.

        The body type has its own content. Each response class with a media
        type adds that media type. ``JSON`` can hold each JSON value, and
        ``Response`` each media type. Thus, with no body type, their schema is
        empty: it accepts each value. A redirect has no content.
        """
        content: dict[str, OpenAPIMediaType] = {}
        if body_type is not None:
            content.update(self._response_type_content(body_type))
        any_body_classes = []
        for cls in classes:
            if issubclass(cls, Redirect):
                continue
            media = _response_class_media(cls)
            if media is None:
                any_body_classes.append(cls)
            else:
                content.setdefault(media[0], OpenAPIMediaType(schema=media[1]))
        if any_body_classes and body_type is None:
            media_type = "application/json" if all(issubclass(cls, JSON) for cls in any_body_classes) else "*/*"
            content.setdefault(media_type, OpenAPIMediaType(schema=Schema()))
        elif any_body_classes and set(content) != {"application/json"}:
            # ``JSON("ok")`` of ``-> str | JSON`` is JSON, not text. Its body has the full body type.
            content["application/json"] = OpenAPIMediaType(
                schema=self._type_to_schema(body_type, register_component=True)
            )
        return content or None

    def _response_type_content(self, response_type: Any) -> dict[str, OpenAPIMediaType] | None:
        """Return the content of a response type, by the media type of each result.

        Bolt sends a ``str`` result as text/plain and a ``bytes`` result as
        application/octet-stream. Each other result is JSON. Thus ``str | None``
        has a text/plain string and an application/json null.
        """
        body_type, classes = split_response_annotation(response_type)
        if classes:
            return self._response_class_content(classes, body_type)
        # ``Annotated`` and a ``type`` alias do not change the media type of a result.
        unwrapped = _unwrap_annotated(response_type)
        arms = get_args(unwrapped) if get_origin(unwrapped) in (Union, UnionType) else (unwrapped,)
        plain_arms = [_unwrap_annotated(arm) for arm in arms]
        json_arms = [arm for arm, plain in zip(arms, plain_arms, strict=True) if plain not in (str, bytes, bytearray)]
        if len(json_arms) == len(arms):
            schema = self._type_to_schema(response_type, register_component=True)
            examples = _build_union_examples(response_type)
            return {"application/json": OpenAPIMediaType(schema=schema, examples=examples)}

        content: dict[str, OpenAPIMediaType] = {}
        if str in plain_arms:
            content[_STR_MEDIA[0]] = OpenAPIMediaType(schema=_STR_MEDIA[1])
        if bytes in plain_arms or bytearray in plain_arms:
            content[_BYTES_MEDIA[0]] = OpenAPIMediaType(schema=_BYTES_MEDIA[1])
        if not json_arms:
            return content
        # The JSON results: the type with no str arm and no bytes arm.
        json_type = json_arms[0]
        for arm in json_arms[1:]:
            json_type = json_type | arm
        if len(json_arms) == 2 and type(None) in json_arms:
            # A None result is the JSON null, so T | None keeps its null arm.
            value_type = json_arms[0] if json_arms[1] is type(None) else json_arms[1]
            value_schema = self._type_to_schema(value_type, register_component=True)
            schema = self._union_schema([value_schema], has_none=True, tagged=False)
        else:
            schema = self._type_to_schema(json_type, register_component=True)
        content["application/json"] = OpenAPIMediaType(schema=schema, examples=_build_union_examples(json_type))
        return content

    def _extract_responses(
        self, meta: dict[str, Any], handler_id: int, *, method: str = "", path: str = ""
    ) -> dict[str, OpenAPIResponse]:
        """Extract OpenAPI responses from handler metadata.

        Args:
            meta: Handler metadata.
            handler_id: Handler ID for checking authentication requirements.

        Returns:
            Dictionary mapping status codes to Response objects.
        """
        responses: dict[str, OpenAPIResponse] = {}

        if meta.get("is_multi_response"):
            # Multi-response mode: per-status-code response schemas
            response_map = meta["response_map"]
            for code in sorted(c for c in response_map if isinstance(c, int)):
                resp_type = response_map[code]
                desc = http.client.responses.get(code, f"Response {code}")
                if resp_type is None:
                    responses[str(code)] = OpenAPIResponse(description=desc)
                else:
                    responses[str(code)] = OpenAPIResponse(
                        description=desc,
                        content=self._response_type_content(resp_type),
                    )
            # Ellipsis catch-all → OpenAPI "default" response
            if ... in response_map:
                ellipsis_type = response_map[...]
                if ellipsis_type is None:
                    responses["default"] = OpenAPIResponse(description="Default response")
                else:
                    responses["default"] = OpenAPIResponse(
                        description="Default response",
                        content=self._response_type_content(ellipsis_type),
                    )
            # fall through to error response logic below
        else:
            # Single-response mode (existing behavior, unchanged)
            # Get response type
            response_type = meta.get("response_type")
            default_status = meta.get("default_status_code", 200)

            response_class = meta.get("response_class")
            # ``-> StreamingResponse`` names the response class. It is not the type of a JSON body.
            body_type, annotated_classes = split_response_annotation(response_type)
            if annotated_classes:
                response_type = body_type
                if (
                    response_class is None
                    and body_type is None
                    and all(issubclass(cls, Redirect) for cls in annotated_classes)
                ):
                    response_class = Redirect
            has_type = bool(response_type) and response_type != inspect._empty
            media = _response_class_media(response_class)
            if response_class is None and not annotated_classes and (response_type is str or response_type is bytes):
                # Bolt sends a str as text and bytes as they are. Neither is a JSON body.
                media = _STR_MEDIA if response_type is str else _BYTES_MEDIA
                has_type = False

            if response_class is not None and issubclass(response_class, Redirect):
                # A redirect has no body; the default 200 is meaningless here.
                status = default_status if default_status != 200 else 307
                responses[str(status)] = OpenAPIResponse(
                    description=http.client.responses.get(status, "Redirect"),
                    headers={"Location": OpenAPIHeader(schema=Schema(type="string"))},
                )
            elif media is not None:
                media_type, body_schema = media
                if has_type:
                    body_schema = self._type_to_schema(response_type, register_component=True)
                responses[str(default_status)] = OpenAPIResponse(
                    description="Successful response",
                    content={media_type: OpenAPIMediaType(schema=body_schema)},
                )
            elif annotated_classes:
                responses[str(default_status)] = OpenAPIResponse(
                    description="Successful response",
                    content=self._response_class_content(annotated_classes, body_type),
                )
            elif has_type:
                responses[str(default_status)] = OpenAPIResponse(
                    description="Successful response",
                    content=self._response_type_content(response_type),
                )
            else:
                # Opaque JSON: nothing to type. Recorded for strict mode.
                self._opaque_operations.append(f"{method} {path}")
                responses[str(default_status)] = OpenAPIResponse(
                    description="Successful response",
                    content={
                        "application/json": OpenAPIMediaType(schema=Schema(type="object")),
                    },
                )

        # Add common error responses if enabled in config
        if self.config.include_error_responses:
            # Bolt validates each parameter and the request body, so each of them can give a 422.
            sources = {f.source for f in self._route_fields(meta)}
            has_parameters = not sources.isdisjoint(_PARAMETER_SOURCES)
            has_form = not sources.isdisjoint(_FORM_SOURCES)
            has_request_body = bool(meta.get("body_struct_param")) or has_form or "body" in sources

            if has_request_body or has_parameters:
                # 422 Unprocessable Entity - validation errors
                content = self._validation_error_content(text_detail=has_parameters or has_form)
                declared = responses.get("422")
                if declared is None:
                    responses["422"] = OpenAPIResponse(
                        description="Validation Error - Request data failed validation",
                        content=content,
                    )
                else:
                    # The route also sends its own 422, for example HTTPException(422, body=...).
                    responses["422"] = replace(declared, content=self._merge_content(declared.content, content))

        return responses

    @staticmethod
    def _merge_content(
        declared: dict[str, OpenAPIMediaType] | None,
        generated: dict[str, OpenAPIMediaType] | None,
    ) -> dict[str, OpenAPIMediaType] | None:
        """The content of a response that can send the declared body or the generated body.

        A media type with both bodies gets ``anyOf``. The two schemas have no tag,
        and one body can match both, so ``oneOf`` can reject a valid body.
        """
        merged = dict(declared or {})
        for media_type, media in (generated or {}).items():
            existing = merged.get(media_type)
            if existing is None or existing.schema is None:
                merged[media_type] = media
            else:
                merged[media_type] = replace(existing, schema=Schema(any_of=[existing.schema, media.schema]))
        return merged or None

    def _validation_error_content(self, *, text_detail: bool = False) -> dict[str, OpenAPIMediaType] | None:
        """The content of a 422 response, as the error formatter of the API sends it.

        Without a formatter, the body is the default ``{"detail": [...]}``. With
        ``text_detail``, the detail can also be a text: Bolt sends a text for a
        parameter of the wrong type and for a missing parameter or form field. A
        formatter can declare its body with ``error_schema``. For a formatter
        with no declaration, the result is None. Bolt cannot know the media type
        or the shape of its body. A generated client parses the body that a
        schema shows, so a guess can break the client.
        """
        formatter = self.api._error_formatter
        if formatter is None:
            schema = self._get_validation_error_schema()
            if text_detail:
                errors = schema.properties["detail"]
                text = Schema(type="string", description="Validation error message")
                schema = replace(schema, properties={"detail": Schema(any_of=[errors, text])})
            return {"application/json": OpenAPIMediaType(schema=schema)}
        declared = getattr(formatter, "__bolt_error_schema__", None)
        if declared is None:
            self._untyped_errors = True
            return None
        schema = self._type_to_schema(declared.schema, register_component=True)
        return {declared.media_type: OpenAPIMediaType(schema=schema)}

    def _get_validation_error_schema(self) -> Schema:
        """Get schema for 422 validation error responses.

        FastAPI-compatible format: {"detail": [array of validation errors]}

        Returns:
            Schema for validation errors matching FastAPI format.
        """
        return Schema(
            type="object",
            properties={
                "detail": Schema(
                    type="array",
                    description="List of validation errors",
                    items=Schema(
                        type="object",
                        properties={
                            "type": Schema(
                                type="string",
                                description="Error type",
                                example="validation_error",
                            ),
                            "loc": Schema(
                                type="array",
                                description="Location of the error (field path)",
                                items=Schema(
                                    one_of=[
                                        Schema(type="string"),
                                        Schema(type="integer"),
                                    ]
                                ),
                                example=["body", "is_active"],
                            ),
                            "msg": Schema(
                                type="string",
                                description="Error message",
                                example="Expected `bool`, got `int`",
                            ),
                            "input": Schema(
                                description="The input value that caused the error (optional)",
                            ),
                        },
                        required=["type", "loc", "msg"],
                    ),
                ),
            },
            required=["detail"],
        )

    def _register_security_schemes(self, openapi: OpenAPI) -> None:
        """Put the security schemes of the auth backends into the components.

        ``_extract_security`` collects the schemes. A scheme of the config
        with the same name stays as the user wrote it.
        """
        if not self._security_schemes:
            return
        openapi.components.security_schemes = {**self._user_security_schemes, **self._security_schemes}

    def _security_scheme_name(self, name: str, scheme: SecurityScheme) -> str:
        """Return the name of ``scheme`` in the document, and record the scheme.

        Two backends of one kind can read from different places, for example
        two API key headers. Each place gets its own scheme: the second one
        has the name with the suffix ``2``.
        """
        if name in self._user_security_schemes:
            return name
        candidate = name
        number = 1
        while self._security_schemes.get(candidate, scheme) != scheme:
            number += 1
            candidate = f"{name}{number}"
        self._security_schemes[candidate] = scheme
        return candidate

    def _extract_security(self, handler_id: int) -> list[dict[str, list[str]]] | None:
        """Extract security requirements from handler middleware.

        The list has one entry for each backend of the route. A request needs
        only one of them. The call also records the scheme of each backend
        for ``_register_security_schemes``.

        Args:
            handler_id: Handler ID.

        Returns:
            List of SecurityRequirement objects or None.
        """
        middleware_meta = self.api._handler_middleware.get(handler_id, {})
        auth_config = middleware_meta.get("_auth_backend_instances")

        if not auth_config:
            return None

        security: list[dict[str, list[str]]] = []
        for backend in auth_config:
            named_scheme = _backend_security_scheme(backend)
            if named_scheme is None:
                continue
            requirement = {self._security_scheme_name(*named_scheme): []}
            if requirement not in security:
                security.append(requirement)

        return security or None

    def _add_auth_error_responses(self, responses: dict[str, OpenAPIResponse], handler_id: int) -> None:
        """Add the 401 and the 403 that the auth backends and the guards of a route can send.

        A route with no auth backend gets none. The guards run in order, and
        ``AllowAny`` stops them, as in Rust. ``IsAuthenticated`` and
        ``Requires`` reject a request with no user: 401. ``Requires`` can deny
        a user: 403. A session backend with ``login_url`` redirects a request
        with no user to the login page: 302 in place of the 401.
        """
        middleware_meta = self.api._handler_middleware.get(handler_id, {})
        backends = middleware_meta.get("_auth_backend_instances")
        if not backends:
            return

        needs_user = can_deny = False
        for guard in middleware_meta.get("guards", ()):
            if guard["type"] == "allow_any":
                break
            needs_user = True
            can_deny = can_deny or guard["type"] == "requires"
        if not needs_user:
            return

        # Rust takes the first session backend of the route.
        session = next((backend for backend in backends if backend.scheme_name == "session"), None)
        if session is not None and session.login_url is not None:
            responses.setdefault(
                "302",
                OpenAPIResponse(
                    description="Found - Redirect to the login page",
                    headers={"Location": OpenAPIHeader(schema=Schema(type="string"))},
                ),
            )
        else:
            challenge = OpenAPIHeader(
                schema=Schema(type="string"), description="The authentication challenge of the route"
            )
            self._add_error_response(
                responses,
                "401",
                "Unauthorized - The request has no valid credential",
                headers={"WWW-Authenticate": challenge},
            )
        if can_deny:
            self._add_error_response(responses, "403", "Forbidden - A guard of the route denies the user")

    def _add_error_response(
        self,
        responses: dict[str, OpenAPIResponse],
        status: str,
        description: str,
        *,
        headers: dict[str, OpenAPIHeader] | None = None,
    ) -> None:
        """Add an error response of the Rust core, with the error body of the API.

        A response that the route declares for this status keeps its
        description. Its content shows the two bodies.
        """
        content = self._error_content()
        declared = responses.get(status)
        if declared is None:
            responses[status] = OpenAPIResponse(description=description, headers=headers, content=content)
            return
        responses[status] = replace(
            declared,
            headers={**(headers or {}), **(declared.headers or {})} or None,
            content=self._merge_content(declared.content, content),
        )

    def _error_content(self) -> dict[str, OpenAPIMediaType] | None:
        """The content of an error response with no field errors, such as a 401 or a 403.

        Without a formatter, the body is ``{"detail": "<message>"}``. A
        formatter gives the body that it declares with ``error_schema``, or no
        content when it declares none.
        """
        formatter = self.api._error_formatter
        if formatter is None:
            schema = Schema(
                type="object",
                properties={"detail": Schema(type="string", description="Error message")},
                required=["detail"],
            )
            return {"application/json": OpenAPIMediaType(schema=schema)}
        declared = getattr(formatter, "__bolt_error_schema__", None)
        if declared is None:
            self._untyped_errors = True
            return None
        schema = self._type_to_schema(declared.schema, register_component=True)
        return {declared.media_type: OpenAPIMediaType(schema=schema)}

    def _extract_tags(self, handler: Any) -> list[str] | None:
        """Extract tags for grouping operations.

        Args:
            handler: Handler function.

        Returns:
            List of tag names or None.
        """
        # Use module name as tag
        if hasattr(handler, "__module__"):
            module_parts = handler.__module__.split(".")
            if len(module_parts) > 0:
                # Use last part of module name (e.g., "users" from "myapp.api.users")
                tag = module_parts[-1]
                if tag == "api" and len(module_parts) > 1:
                    # If last part is "api", use the second-to-last part
                    # e.g., "users.api" -> "users"
                    tag = module_parts[-2]
                if tag != "api":  # Skip generic "api" tag
                    return [tag.capitalize()]

        return None

    def _collect_tags(self, collected_tag_names: set[str]) -> list[Tag] | None:
        """Collect and merge tags from operations with config tags.

        Args:
            collected_tag_names: Set of tag names collected from operations.

        Returns:
            List of Tag objects or None if no tags.
        """
        if not collected_tag_names and not self.config.tags:
            return None

        # Start with existing tags from config
        tag_objects: dict[str, Tag] = {}
        if self.config.tags:
            for tag in self.config.tags:
                tag_objects[tag.name] = tag

        # Add tags from operations (if not already defined in config)
        for tag_name in sorted(collected_tag_names):
            if tag_name not in tag_objects:
                # Create Tag object with just the name (no description)
                tag_objects[tag_name] = Tag(name=tag_name)

        # Return sorted list of Tag objects
        return list(tag_objects.values()) if tag_objects else None

    def _type_to_schema(
        self, type_annotation: Any, register_component: bool = False, *, null_arm: bool = True
    ) -> Schema | Reference:
        """Convert a Python type annotation or msgspec.inspect node to an OpenAPI Schema.

        Args:
            type_annotation: Python type annotation or ``msgspec.inspect`` node.
            register_component: Whether to register complex types as components.
            null_arm: False for a parameter or a form field. Such a value cannot
                be null, and ``required: false`` says that it is optional. Thus
                ``T | None`` gives the schema of ``T``.

        Returns:
            Schema or Reference object.
        """
        if type_annotation is None or type_annotation == inspect._empty:
            return Schema(type="object")

        # msgspec.inspect nodes (Metadata, IntType, StructType, ...) dispatch by
        # class name; nodes without a handler (AnyType, NoneType, RawType, ...)
        # are a generic object. Everything else is a ``typing`` annotation.
        node_cls = type(type_annotation)
        if node_cls.__module__ == "msgspec.inspect":
            node_handler = _MSGSPEC_NODE_HANDLERS.get(node_cls.__name__)
            if node_handler is None:
                return Schema(type="object")
            return node_handler(self, type_annotation, register_component)
        return self._typing_to_schema(type_annotation, register_component, null_arm)

    def _typing_to_schema(
        self, type_annotation: Any, register_component: bool, null_arm: bool = True
    ) -> Schema | Reference:
        """Convert a raw ``typing`` annotation (not a msgspec.inspect node)."""
        # A NewType or a ``type`` alias documents the type it names, as msgspec decodes it.
        type_annotation = resolve_type_alias(type_annotation)
        # A documented custom type (e.g. ``Email = Annotated[str, Meta(...)]``)
        # used directly as a response model — bare or nested (``list[Email]``) —
        # still carries its msgspec Meta. Normalize it through msgspec.inspect so
        # it renders identically to the same type used as a Struct field. Param
        # markers like Query() are not msgspec.Meta, so ``Annotated[T, Query()]``
        # unwraps to ``T`` below. (#235)
        if get_origin(type_annotation) is Annotated:
            args = get_args(type_annotation)
            if any(isinstance(m, msgspec.Meta) for m in args[1:]):
                return self._type_to_schema(
                    msgspec.inspect.type_info(type_annotation), register_component=register_component
                )
            type_annotation = args[0]

        # Optional[T] -> T for a parameter (single non-None arg only; multi-arm
        # unions like ``A | B | None`` go to _union_schema so every arm is preserved).
        # T goes through this method again, so ``Annotated[int, Meta(ge=1)] | None``
        # shows the constraints of its value. Each other ``T | None`` goes to
        # _union_schema, which keeps the null arm.
        if not null_arm and is_optional(type_annotation):
            non_none_args = [arg for arg in get_args(type_annotation) if arg is not type(None)]
            if len(non_none_args) == 1:
                return self._typing_to_schema(non_none_args[0], register_component)

        # A bare list, set, frozenset or tuple has no origin. msgspec reads it as items of any type.
        type_annotation = _BARE_COLLECTIONS.get(type_annotation, type_annotation)
        origin_handler = _TYPING_ORIGIN_HANDLERS.get(get_origin(type_annotation))
        if origin_handler is not None:
            return origin_handler(self, get_args(type_annotation), register_component)

        if type_annotation is UploadFile:
            return Schema(type="string", format="binary")
        # Bare or parametrized Struct (``Page[UserRead]`` is keyed per parametrization).
        if _struct_origin(type_annotation) is not None:
            if register_component:
                return self._struct_to_component_schema(type_annotation)
            return self._struct_to_schema(type_annotation)
        # Bare enum classes (``-> GateReason``): same promote-or-inline policy
        # as the msgspec EnumType path. (#246)
        if isinstance(type_annotation, type) and issubclass(type_annotation, enum.Enum):
            return self._enum_schema(type_annotation, register_component=register_component)
        # A dataclass, a TypedDict or a NamedTuple: the same component as a struct field of that type.
        if isinstance(type_annotation, type) and (
            is_dataclass(type_annotation)
            or is_typeddict(type_annotation)
            or (issubclass(type_annotation, tuple) and hasattr(type_annotation, "_fields"))
        ):
            return self._type_to_schema(msgspec.inspect.type_info(type_annotation), register_component)
        primitive = _PRIMITIVE_SCHEMAS.get(type_annotation)
        return Schema(**primitive) if primitive is not None else Schema(type="object")

    def _struct_to_schema(self, struct_type: type, *, register_component: bool = False) -> Schema:
        """Convert msgspec.Struct to inline OpenAPI Schema.

        For tagged unions (``msgspec.Struct, tag=...``), msgspec injects the
        tag/tag_field on the wire but they're not in ``struct_info.fields``.
        We surface them here as an ``enum=[tag]`` property so the schema
        round-trips correctly through Swagger UI examples and generated
        clients can use the field as a discriminator. Matches Litestar's
        ``StructSchemaPlugin`` behaviour.

        ``title`` is set to the struct class name so Swagger UI labels
        ``oneOf`` arms with the variant name (e.g. ``PostActivity``)
        instead of the positional fallback (``#0``, ``#1``, ``#2``).

        ``description`` is carried from the struct's (cleaned) ``__doc__``,
        matching the shape ``msgspec.json.schema_components`` produces. This
        is what ``openapi-typescript`` and similar codegen tools surface as
        JSDoc on generated types — without it every consumer-side type loses
        its hover-documentation.

        Args:
            struct_type: msgspec.Struct type.
            register_component: Whether nested complex types (enums, structs)
                should be registered as named components + ``$ref`` rather than
                inlined. True for body/response schemas, False for inline use.

        Returns:
            Schema object.
        """
        struct_info = msgspec.inspect.type_info(struct_type)
        properties = {}
        required = []

        # Only a Serializer has fields that are in one of its two schemas.
        serializer = self._serializer_class(struct_type)
        read_only = serializer.__read_only_fields__ if serializer else frozenset()
        write_only = serializer.__write_only_fields__ if serializer else frozenset()
        not_in_output = self._fields_not_in_output(serializer) if serializer else frozenset()
        field_configs = self._field_configs(struct_type)

        for field in struct_info.fields:
            field_config = field_configs.get(field.name)
            if not self._field_in_schema(field_config):
                continue
            is_read_only = field.name in read_only
            if is_read_only and self._input_schema:
                continue
            # The schema of a response has the fields that dump() returns.
            if field.name in not_in_output and not self._input_schema:
                continue
            field_name, field_schema, field_required = self._msgspec_field_schema(
                field, field_config, register_component=register_component
            )
            if is_read_only:
                field_schema = self._with_keywords(field_schema, read_only=True)
            elif field.name in write_only:
                field_schema = self._with_keywords(field_schema, write_only=True)
            properties[field_name] = field_schema

            # Check if required
            if field_required:
                required.append(field_name)

        tag_field = getattr(struct_info, "tag_field", None)
        tag = getattr(struct_info, "tag", None)
        if tag_field and tag is not None:
            properties[tag_field] = self._enum_values_schema([tag])
            required.append(tag_field)

        if serializer is not None and not self._input_schema:
            self._add_computed_fields(serializer, properties, required, register_component)

        # Pull `description` from the struct's *own* docstring only (see
        # _own_docstring — avoids inheriting msgspec.Struct's base docstring).
        # Matches `msgspec.json.schema_components` behavior.
        return Schema(
            title=_type_display_name(struct_type),
            type="object",
            description=self._own_docstring(_struct_origin(struct_type) or struct_type),
            properties=properties,
            required=required or None,
        )

    @staticmethod
    def _serializer_class(struct_type: Any) -> Any:
        """The Serializer class of a struct type, with its field metadata collected. None for each other struct."""
        cls = _struct_origin(struct_type)
        if not getattr(cls, "__is_bolt_serializer__", False):
            return None
        cls._ensure_dump_ready()
        return cls

    @staticmethod
    def _fields_not_in_output(serializer: Any) -> frozenset[str]:
        """The struct fields that ``dump()`` leaves out: ``write_only`` and ``field(exclude=True)``."""
        dumped = {spec.field_name for spec in serializer._dump_field_specs}
        return frozenset(name for name in serializer.__struct_fields__ if name not in dumped)

    @staticmethod
    def _with_keywords(schema: Schema | Reference, **keywords: Any) -> Schema:
        """Add keywords to an inline schema, or next to a component reference."""
        if isinstance(schema, Schema):
            return replace(schema, **keywords)
        return Schema(all_of=[schema], **keywords)

    def _add_computed_fields(
        self, serializer: Any, properties: dict[str, Any], required: list[str], register_component: bool
    ) -> None:
        """Add the ``@computed_field`` methods of a serializer to its response schema.

        Each one is required and read-only: ``dump()`` returns it, and input cannot set it.
        """
        for field_name, config in serializer.__computed_fields__.items():
            if not config.include_in_schema:
                continue
            if config.return_type is Any:
                # No return annotation: each value is valid.
                schema: Schema | Reference = Schema()
            else:
                schema = self._type_to_schema(
                    msgspec.inspect.type_info(config.return_type), register_component=register_component
                )
            description = config.description or inspect.getdoc(getattr(serializer, config.method_name))
            properties[field_name] = self._with_keywords(
                schema,
                read_only=True,
                **self._schema_kwargs(
                    description=description,
                    title=config.title,
                    examples=config.examples,
                    deprecated=config.deprecated or None,
                ),
            )
            required.append(field_name)

    def _has_two_schemas(self, serializer: Any) -> bool:
        """Tell if the request body schema of a serializer class is not its response schema."""
        serializer._ensure_dump_ready()
        return bool(
            serializer.__read_only_fields__
            or self._fields_not_in_output(serializer)
            or any(config.include_in_schema for config in serializer.__computed_fields__.values())
        )

    def _component_key(self, struct_type: Any) -> Any:
        """The registry key of a struct: the type, or its input variant in a request body."""
        if not (self._input_schema and any_serializer(struct_type, self._has_two_schemas)):
            return struct_type
        key = self._input_components.get(struct_type)
        if key is None:
            key = self._input_components[struct_type] = _InputComponent(struct_type)
        return key

    def _register_component(self, cls: type, build_schema: Callable[[], Schema]) -> Reference:
        """Register ``cls`` as a component (by type identity) and return its shared Reference.

        Keyed by the type, not its name: the actual ``$ref`` string is left empty
        until ``_finalize_component_names`` runs, so two same-named types from
        different modules can both be registered here and later disambiguated
        instead of one stealing the other's name. Returns the *same* Reference
        instance on every call for a given type, so stamping its ``ref`` once at
        finalize time updates every use site — including refs nested inside
        ``allOf``/``anyOf`` wrappers built by ``_with_default``/``_union_schema``.

        The Reference is stored *before* ``build_schema`` runs so that a
        self-referential type (e.g. ``TreeNode`` with ``children: list[TreeNode]``)
        re-entering this method gets the existing Reference instead of recursing
        infinitely.
        """
        ref = self._component_ref.get(cls)
        if ref is not None:
            return ref
        ref = Reference(ref="")  # named in _finalize_component_names
        self._component_ref[cls] = ref
        self._component_schema[cls] = build_schema()
        return ref

    def _struct_to_component_schema(self, struct_type: type) -> Reference:
        """Convert msgspec.Struct to a component schema and return its reference."""
        return self._register_component(
            self._component_key(struct_type),
            lambda: self._struct_to_schema(struct_type, register_component=True),
        )

    def _enum_to_component_schema(self, enum_cls: type) -> Reference:
        """Register a named enum class as a component schema and return its reference.

        Parallels ``_struct_to_component_schema``: named enums (``enum.Enum`` /
        msgspec ``EnumType`` / Django ``TextChoices``/``IntegerChoices``) become
        reusable ``#/components/schemas/<Name>`` entries + ``$ref`` so codegen
        tools can emit a shared type, and the enum's docstring survives as
        ``description``. The narrowest fitting ``type`` is inferred from the
        member values, and ``title`` is set to the (short) class name — matching
        the shape ``msgspec.json.schema_components`` produces for enums.
        """

        def build() -> Schema:
            schema = self._enum_values_schema([e.value for e in enum_cls])
            # Read the enum's *own* docstring (not an inherited one), like structs.
            # Title stays the short class name even when the component is keyed by a
            # qualified name on collision, matching msgspec.
            return replace(schema, title=enum_cls.__name__, description=self._own_docstring(enum_cls))

        return self._register_component(enum_cls, build)

    def _finalize_component_names(self) -> None:
        """Assign final names to every registered component and populate self.schemas.

        Two-pass naming, mirroring ``msgspec.json.schema_components``: a component
        keeps its short ``__name__`` unless another *distinct* type shares it, in
        which case every colliding type expands to its normalized
        ``module.qualname`` so all of them coexist. Each type's shared Reference is
        stamped in place, updating all of its use sites at once.
        """

        # An input variant keeps the name of its class if the class has no other schema.
        for struct_type, variant in self._input_components.items():
            if variant in self._component_ref and struct_type not in self._component_ref:
                variant.set_name(suffix="")

        def normalize(name: str) -> str:
            return re.sub(r"[^a-zA-Z0-9.\-_]", "_", name)

        def fullname(cls: type) -> str:
            origin = get_origin(cls) or cls
            display = _type_display_name(cls)
            return normalize(f"{origin.__module__}.{display.replace(origin.__name__, origin.__qualname__, 1)}")

        # First map name -> type, expanding only the names that actually collide.
        names: dict[str, type] = {}
        conflicts: set[str] = set()

        def assign(name: str, cls: type) -> None:
            existing = names.get(name)
            if existing is not None and existing is not cls:
                # Even the qualified names match (same module + qualname) — the
                # types are genuinely indistinguishable by name. Fail loudly
                # rather than emit a $ref that resolves to the wrong shape.
                raise ComponentNameCollisionError(name, cls, existing)
            names[name] = cls

        for cls in self._component_ref:
            short = normalize(_type_display_name(cls))
            if short in names and names[short] is not cls:
                # First collision on this short name: re-home the incumbent under
                # its qualified name and mark the short name as conflicted.
                incumbent = names.pop(short)
                conflicts.add(short)
                assign(fullname(incumbent), incumbent)
            if short in conflicts:
                assign(fullname(cls), cls)
            else:
                assign(short, cls)

        self._qualified_components = [fullname(names[n]) for n in sorted(names) if n not in conflicts and "." in n]

        # Stamp each shared Reference and publish the schema under its final name.
        for name, cls in names.items():
            self._component_ref[cls].ref = f"#/components/schemas/{name}"
            self.schemas[name] = self._component_schema[cls]


# --- _type_to_schema dispatch tables ---------------------------------------
#
# Handlers receive ``(generator, node_or_args, register_component)``. The
# msgspec table is keyed by the ``msgspec.inspect`` node class name; the typing
# table is keyed by ``get_origin(annotation)`` and receives ``get_args``.


def _node_metadata(gen: SchemaGenerator, node: Any, register: bool) -> Schema | Reference:
    # ``Annotated[T, Meta(...)]`` with informational fields (title/description/
    # examples/extra_json_schema) arrives as a ``Metadata`` wrapper: ``.type`` is
    # the constrained ``*Type``; ``.extra_json_schema`` holds the docs. Every
    # documented custom type in ``serializers.types`` takes this path. (#235)
    base = gen._type_to_schema(node.type, register_component=register)
    extra = getattr(node, "extra_json_schema", None)
    if not extra:
        return base
    # Constraints already live on ``base``. A reference is shared by each use of
    # its component, so the docs go next to the ``$ref``, as OpenAPI 3.1 allows. (#945)
    if isinstance(base, Reference):
        base = ReferenceWithKeywords(reference=base)
    return gen._apply_json_schema_extra(base, extra)


def _node_str(gen: SchemaGenerator, node: Any, register: bool) -> Schema:
    return Schema(
        **gen._schema_kwargs(
            type="string", min_length=node.min_length, max_length=node.max_length, pattern=node.pattern
        )
    )


def _node_named_tuple(gen: SchemaGenerator, node: Any, register: bool) -> Reference:
    """A NamedTuple: msgspec encodes it as an array, with one schema for each position."""
    cls = node.cls

    def build() -> Schema:
        items: list[Schema | Reference] = []
        required = 0
        for field in node.fields:
            _name, field_schema, field_required = gen._msgspec_field_schema(field, register_component=True)
            items.append(field_schema)
            required += field_required
        return Schema(
            **gen._schema_kwargs(
                title=_type_display_name(cls),
                description=gen._own_docstring(cls),
                type="array",
                prefix_items=items or None,
                min_items=required,
                max_items=len(items),
            )
        )

    return gen._register_component(cls, build)


def _node_struct(gen: SchemaGenerator, node: Any, register: bool) -> Schema | Reference:
    # Always a component so self-referential types emit a $ref instead of
    # recursing forever; _struct_to_component_schema guards re-entry.
    return gen._struct_to_component_schema(node.cls)


def _node_union(gen: SchemaGenerator, node: Any, register: bool) -> Schema | Reference:
    # String comparison: msgspec.inspect.NoneType is not builtins.NoneType.
    types = list(node.types)
    non_none = [t for t in types if type(t).__name__ != "NoneType"]
    has_none = len(non_none) != len(types)
    if not non_none:
        return Schema(type="null") if has_none else Schema(type="object")
    inner = [gen._type_to_schema(t, register_component=register) for t in non_none]
    return gen._union_schema(inner, has_none=has_none, tagged=_is_tagged_struct_union(non_none))


def _node_list(gen: SchemaGenerator, node: Any, register: bool) -> Schema:
    """A list, a set, a frozenset or a ``tuple[T, ...]``: an array with one item type."""
    item_type = getattr(node, "item_type", None)
    items = gen._type_to_schema(item_type, register_component=register) if item_type else Schema(type="object")
    return Schema(
        **gen._schema_kwargs(
            type="array",
            items=items,
            min_items=node.min_length,
            max_items=node.max_length,
            # msgspec.json.schema also gives uniqueItems. msgspec drops a repeated item, it does not reject it.
            unique_items=True if type(node).__name__ in ("SetType", "FrozenSetType") else None,
        )
    )


def _node_tuple(gen: SchemaGenerator, node: Any, register: bool) -> Schema:
    """A fixed ``tuple[A, B]``: one schema for each position, and exactly that many items."""
    count = len(node.item_types)
    return Schema(
        **gen._schema_kwargs(
            type="array",
            prefix_items=[gen._type_to_schema(item, register_component=register) for item in node.item_types] or None,
            min_items=count,
            max_items=count,
        )
    )


def _node_dict(gen: SchemaGenerator, node: Any, register: bool) -> Schema:
    # An untyped value (bare dict / dict[str, Any] -> AnyType) stays
    # additionalProperties: true.
    value_type = getattr(node, "value_type", None)
    typed = value_type is not None and type(value_type).__name__ != "AnyType"
    return gen._mapping_schema(gen._type_to_schema(value_type, register_component=register) if typed else None)


def _node_enum(gen: SchemaGenerator, node: Any, register: bool) -> Schema | Reference:
    # EnumType for plain enums; CustomType for Django TextChoices/IntegerChoices
    # (a metaclass msgspec does not see as a standard enum). Named enums become
    # components + $ref in body contexts and stay inline for params; anonymous
    # ``Literal[...]`` (LiteralType) always stays inline.
    cls = getattr(node, "cls", None)
    if cls is not None and issubclass(cls, enum.Enum):
        return gen._enum_schema(cls, register_component=register)
    return Schema(type="object")


_MSGSPEC_NODE_HANDLERS: dict[str, Callable[[SchemaGenerator, Any, bool], Schema | Reference]] = {
    "Metadata": _node_metadata,
    "IntType": lambda gen, node, _r: gen._numeric_type_schema(node, "integer"),
    "FloatType": lambda gen, node, _r: gen._numeric_type_schema(node, "number"),
    "StrType": _node_str,
    "BoolType": lambda _g, _n, _r: Schema(type="boolean"),
    # msgspec writes and reads bytes in JSON as base64 text.
    "BytesType": lambda _g, _n, _r: Schema(type="string", content_encoding="base64"),
    "ByteArrayType": lambda _g, _n, _r: Schema(type="string", content_encoding="base64"),
    "MemoryViewType": lambda _g, _n, _r: Schema(type="string", content_encoding="base64"),
    # Any value: an empty schema. msgspec.Raw holds JSON of any type.
    "AnyType": lambda _g, _n, _r: Schema(),
    "RawType": lambda _g, _n, _r: Schema(),
    "NoneType": lambda _g, _n, _r: Schema(type="null"),
    "DateTimeType": lambda _g, _n, _r: Schema(type="string", format="date-time"),
    "DateType": lambda _g, _n, _r: Schema(type="string", format="date"),
    "TimeType": lambda _g, _n, _r: Schema(type="string", format="time"),
    "UUIDType": lambda _g, _n, _r: Schema(type="string", format="uuid"),
    "TimeDeltaType": lambda _g, _n, _r: Schema(type="string", format="duration"),
    "DecimalType": lambda _g, _n, _r: Schema(type="string", format="decimal"),
    "StructType": _node_struct,
    # A dataclass and a TypedDict are JSON objects, as a struct is.
    "DataclassType": _node_struct,
    "TypedDictType": _node_struct,
    "NamedTupleType": _node_named_tuple,
    "UnionType": _node_union,
    "ListType": _node_list,
    "SetType": _node_list,
    "FrozenSetType": _node_list,
    "VarTupleType": _node_list,
    "TupleType": _node_tuple,
    "DictType": _node_dict,
    "EnumType": _node_enum,
    "CustomType": _node_enum,
    "LiteralType": lambda gen, node, _r: gen._enum_values_schema(node.values),
}


def _origin_union(gen: SchemaGenerator, args: tuple[Any, ...], register: bool) -> Schema | Reference:
    non_none = [arg for arg in args if arg is not type(None)]
    inner = [gen._type_to_schema(arg, register_component=register) for arg in non_none]
    return gen._union_schema(inner, has_none=len(non_none) != len(args), tagged=_is_tagged_struct_union(non_none))


def _origin_list(gen: SchemaGenerator, args: tuple[Any, ...], register: bool) -> Schema:
    item_type = args[0] if args else Any
    return Schema(type="array", items=gen._type_to_schema(item_type, register_component=register))


def _origin_set(gen: SchemaGenerator, args: tuple[Any, ...], register: bool) -> Schema:
    item_type = args[0] if args else Any
    return Schema(type="array", items=gen._type_to_schema(item_type, register_component=register), unique_items=True)


def _origin_tuple(gen: SchemaGenerator, args: tuple[Any, ...], register: bool) -> Schema:
    # tuple[int, ...] has one item type. tuple[int, str] has one type for each position.
    if len(args) == 2 and args[1] is Ellipsis:
        return Schema(type="array", items=gen._type_to_schema(args[0], register_component=register))
    return Schema(
        type="array",
        prefix_items=[gen._type_to_schema(arg, register_component=register) for arg in args] or None,
        min_items=len(args),
        max_items=len(args),
    )


def _origin_dict(gen: SchemaGenerator, args: tuple[Any, ...], register: bool) -> Schema:
    # dict[K] without a value type or dict[str, Any] stays additionalProperties: true.
    value_type = args[1] if len(args) == 2 else None
    typed = value_type is not None and value_type is not Any
    return gen._mapping_schema(gen._type_to_schema(value_type, register_component=register) if typed else None)


_TYPING_ORIGIN_HANDLERS: dict[Any, Callable[[SchemaGenerator, tuple[Any, ...], bool], Schema | Reference]] = {
    Union: _origin_union,
    UnionType: _origin_union,
    list: _origin_list,
    set: _origin_set,
    frozenset: _origin_set,
    tuple: _origin_tuple,
    dict: _origin_dict,
    # Bare typing.Literal does not go through msgspec.inspect.type_info.
    Literal: lambda gen, args, _r: gen._enum_values_schema(args),
}

# The type that msgspec reads for a bare collection: `set` is `set[Any]`, `tuple` is `tuple[Any, ...]`.
_BARE_COLLECTIONS: dict[Any, Any] = {
    list: list[Any],
    set: set[Any],
    frozenset: frozenset[Any],
    tuple: tuple[Any, ...],
}

# Kwargs, not Schema instances: callers may mutate the returned Schema.
# Parameters and form fields keep their raw Python type. Each entry matches the
# schema of the msgspec.inspect node above, so a type documents the same everywhere.
_PRIMITIVE_SCHEMAS: dict[Any, dict[str, str]] = {
    str: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    bool: {"type": "boolean"},
    bytes: {"type": "string", "content_encoding": "base64"},
    Any: {},
    msgspec.Raw: {},
    type(None): {"type": "null"},
    datetime.datetime: {"type": "string", "format": "date-time"},
    datetime.date: {"type": "string", "format": "date"},
    datetime.time: {"type": "string", "format": "time"},
    datetime.timedelta: {"type": "string", "format": "duration"},
    uuid.UUID: {"type": "string", "format": "uuid"},
    decimal.Decimal: {"type": "string", "format": "decimal"},
}
