"""Clear diagnostics for values that cannot enter an OpenAPI JSON schema."""

from __future__ import annotations

from array import array
from collections import UserList, UserString, deque
from collections.abc import ItemsView, Iterable, Iterator, KeysView, Mapping, ValuesView
from dataclasses import fields, is_dataclass
from typing import Any

import msgspec

from .. import _json

__all__ = (
    "OpenAPISchemaError",
    "assert_json_safe",
    "encode_schema",
    "find_unsupported_value",
    "handler_label",
    "unsupported_json_error",
)


class OpenAPISchemaError(ValueError):
    """The OpenAPI schema contains a value that JSON cannot encode."""


class _SafeSchemaDict(dict[str, Any]):
    """A schema dictionary that has already been copied and validated."""


def _format_path(parts: tuple[Any, ...]) -> str:
    """Build a JSON path from container keys and indexes."""
    path = "$"
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        elif isinstance(part, str) and part.isidentifier():
            path += f".{part}"
        else:
            path += f"[{part!r}]"
    return path


_CYCLE = object()


def _is_json_scalar(value: Any) -> bool:
    """Values that msgspec always encodes without a hook or a conversion error."""
    kind = type(value)
    # Non-ASCII text can contain lone surrogates, and very large integers
    # can exceed Python's decimal digit limit. Leave both to the encoder.
    if kind is str:
        return value.isascii()
    if kind is int:
        return value.bit_length() <= 64
    return value is None or kind is bool or kind is float


def _json_safe_copy(
    value: Any,
    _active: set[int] | None = None,
    _iterators: dict[int, tuple[Iterator[Any], list[Any]]] | None = None,
) -> Any:
    """Recursively copy encoder-supported containers and materialize iterators."""
    if _is_json_scalar(value):
        return value
    if _active is None:
        _active = set()
    if _iterators is None:
        _iterators = {}
    identity = id(value)
    if identity in _active:
        return _CYCLE
    _active.add(identity)
    try:
        # Most schema containers are built-in dicts and lists. Skip the
        # collection ABC checks for these, while retaining cycle detection.
        if type(value) is dict:
            return {key: _json_safe_copy(item, _active, _iterators) for key, item in value.items()}
        if type(value) is list:
            return [_json_safe_copy(item, _active, _iterators) for item in value]
        if isinstance(value, Iterator):
            cached = _iterators.get(identity)
            if cached is not None and cached[0] is value:
                return cached[1]
            materialized: list[Any] = []
            # Keep the source alive so its id cannot be reused during this copy.
            _iterators[identity] = (value, materialized)
            materialized.extend(_json_safe_copy(item, _active, _iterators) for item in value)
            return materialized
        # A custom renderer can change a buffer or a Struct in place.
        if isinstance(value, bytearray):
            return value.copy()
        if isinstance(value, memoryview):
            return memoryview(value.tobytes() if value.readonly else bytearray(value))
        if isinstance(value, (set, frozenset)):
            return type(value)(_json_safe_copy(item, _active, _iterators) for item in value)
        if isinstance(value, UserString):
            return value.data
        if isinstance(value, msgspec.Struct):
            # Keep tags, aliases, omit_defaults and array_like as msgspec encodes them.
            # A shallow copy avoids running user __post_init__ a second time.
            result = msgspec.Struct.__copy__(value)
            for name, item in zip(value.__struct_fields__, msgspec.structs.astuple(value), strict=True):
                copied = _json_safe_copy(item, _active, _iterators)
                if copied is not item:
                    msgspec.structs.force_setattr(result, name, copied)
            return result
        if isinstance(value, Mapping):
            return {key: _json_safe_copy(item, _active, _iterators) for key, item in value.items()}
        if isinstance(value, tuple):
            return tuple(_json_safe_copy(item, _active, _iterators) for item in value)
        if isinstance(value, (list, deque, range, array, UserList, KeysView, ValuesView, ItemsView)):
            return [_json_safe_copy(item, _active, _iterators) for item in value]
        return value
    finally:
        _active.remove(identity)


def _schema_items(value: Any) -> Iterable[tuple[Any, Any]] | None:
    """Visit the children of a schema value without encoding or consuming them."""
    if type(value) is list:
        return enumerate(value)
    if type(value) is dict or isinstance(value, Mapping):
        return value.items()
    if isinstance(value, (list, tuple, set, frozenset, deque, range, array, UserList, KeysView, ValuesView, ItemsView)):
        return enumerate(value)
    if isinstance(value, msgspec.Struct):
        items = msgspec.structs.astuple(value)
        config = value.__struct_config__
        if config.array_like:
            return enumerate(items, start=int(config.tag is not None))
        return zip(value.__struct_encode_fields__, items, strict=True)
    if is_dataclass(value) and not isinstance(value, type):
        return ((field.name, getattr(value, field.name)) for field in fields(value))
    return None


def _find_iterator(
    value: Any, parts: tuple[Any, ...] = (), _active: set[int] | None = None
) -> tuple[tuple[Any, ...], Iterator[Any]] | None:
    """Find a nested one-shot iterator without advancing it."""
    if _is_json_scalar(value):
        return None
    if isinstance(value, Iterator):
        return parts, value
    if _active is None:
        _active = set()
    identity = id(value)
    items = _schema_items(value)
    if items is None or identity in _active:
        return None
    _active.add(identity)
    try:
        for key, item in items:
            found = _find_iterator(item, (*parts, key), _active)
            if found is not None:
                return found
    finally:
        _active.remove(identity)
    return None


def _find_unsupported_value(
    value: Any, parts: tuple[Any, ...], _active: set[int] | None = None
) -> tuple[tuple[Any, ...], Any] | None:
    """Find the first value that the OpenAPI JSON encoder cannot encode."""
    if type(value) is not dict and type(value) is not list and isinstance(value, Iterator):
        return parts, value

    if _active is None:
        _active = set()
    items = _schema_items(value)
    if items is not None:
        identity = id(value)
        if identity in _active:
            return parts, value
        _active.add(identity)
        is_mapping = type(value) is dict or isinstance(value, Mapping)
        try:
            for key, item in items:
                if is_mapping:
                    if type(key) is not str or not key.isascii():
                        try:
                            _json.encode({key: None})
                        except (TypeError, ValueError, RecursionError, msgspec.EncodeError):
                            return parts, key
                elif item is msgspec.UNSET and (isinstance(value, msgspec.Struct) or is_dataclass(value)):
                    continue
                if _is_json_scalar(item):
                    continue
                found = _find_unsupported_value(item, (*parts, key), _active)
                if found is not None:
                    return found
        finally:
            _active.remove(identity)
        return None

    try:
        _json.encode(value)
    except (TypeError, ValueError, RecursionError, msgspec.EncodeError):
        return parts, value
    return None


def find_unsupported_value(value: Any) -> tuple[str, Any] | None:
    """Return the path and value of the first JSON-incompatible leaf."""
    # Callers that need iterator support normalize once and retain the copy.
    # Scanning that normalized value must never consume the request-facing
    # iterator a second time.
    if _is_json_scalar(value):
        return None
    found = _find_unsupported_value(value, ())
    if found is None:
        return None
    parts, bad_value = found
    return _format_path(parts), bad_value


def unsupported_json_error(path: str, value: Any) -> OpenAPISchemaError:
    """Build an error for a value that JSON cannot encode."""
    return OpenAPISchemaError(
        f"OpenAPI schema has a value that JSON cannot encode at {path}: {type(value).__name__} {value!r}."
    )


def encode_schema(schema: dict[str, Any]) -> bytes:
    """Encode a schema for JSON or YAML, reporting the path of unsupported values."""
    safe_schema = schema if isinstance(schema, _SafeSchemaDict) else _json_safe_copy(schema)
    try:
        return _json.encode(safe_schema)
    except (TypeError, ValueError, RecursionError, msgspec.EncodeError) as exc:
        bad = find_unsupported_value(safe_schema)
        if bad is None:
            raise
        raise unsupported_json_error(*bad) from exc


def assert_json_safe(value: Any) -> None:
    """Raise ``OpenAPISchemaError`` when a schema value cannot encode as JSON."""
    bad = find_unsupported_value(value)
    if bad is None:
        return
    path, bad_value = bad
    raise unsupported_json_error(path, bad_value)


def handler_label(handler: Any) -> str:
    """Return a readable module and qualified name for a route handler."""
    module = getattr(handler, "__module__", None)
    name = getattr(handler, "__qualname__", None) or getattr(handler, "__name__", None) or repr(handler)
    return f"{module}.{name}" if module else name
