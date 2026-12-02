"""Clear diagnostics for values that cannot enter an OpenAPI JSON schema."""

from __future__ import annotations

from array import array
from collections import UserDict, UserList, UserString, deque
from collections.abc import ItemsView, Iterator, KeysView, Mapping, ValuesView
from dataclasses import fields, is_dataclass
from typing import Any

import msgspec

from .. import _json

__all__ = (
    "OpenAPISchemaError",
    "assert_json_safe",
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


def _json_safe_copy(
    value: Any,
    _active: set[int] | None = None,
    _iterators: dict[int, tuple[Iterator[Any], list[Any]]] | None = None,
) -> Any:
    """Recursively copy encoder-supported containers and materialize iterators."""
    if _active is None:
        _active = set()
    if _iterators is None:
        _iterators = {}
    if isinstance(value, Iterator):
        identity = id(value)
        if identity in _active:
            return _CYCLE
        cached = _iterators.get(identity)
        if cached is not None and cached[0] is value:
            return cached[1]
        materialized: list[Any] = []
        # Keep the source iterator alive with the cached result so its id cannot
        # be reused while this copy is in progress.
        _iterators[identity] = (value, materialized)
        _active.add(identity)
        try:
            materialized.extend(_json_safe_copy(item, _active, _iterators) for item in value)
        finally:
            _active.remove(identity)
        return materialized
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in _active:
            return _CYCLE
        _active.add(identity)
        try:
            return {key: _json_safe_copy(item, _active, _iterators) for key, item in value.items()}
        finally:
            _active.remove(identity)
    if isinstance(value, list):
        identity = id(value)
        if identity in _active:
            return _CYCLE
        _active.add(identity)
        try:
            return [_json_safe_copy(item, _active, _iterators) for item in value]
        finally:
            _active.remove(identity)
    if isinstance(value, tuple):
        identity = id(value)
        if identity in _active:
            return _CYCLE
        _active.add(identity)
        try:
            return tuple(_json_safe_copy(item, _active, _iterators) for item in value)
        finally:
            _active.remove(identity)
    if isinstance(value, (deque, range, array, UserList)):
        identity = id(value)
        if identity in _active:
            return _CYCLE
        _active.add(identity)
        try:
            return [_json_safe_copy(item, _active, _iterators) for item in value]
        finally:
            _active.remove(identity)
    if isinstance(value, UserDict):
        return _json_safe_copy(value.data, _active, _iterators)
    if isinstance(value, UserString):
        return value.data
    if isinstance(value, (KeysView, ValuesView, ItemsView)):
        identity = id(value)
        if identity in _active:
            return _CYCLE
        _active.add(identity)
        try:
            return [_json_safe_copy(item, _active, _iterators) for item in value]
        finally:
            _active.remove(identity)
    return value


def _find_iterator(
    value: Any, parts: tuple[Any, ...] = (), _active: set[int] | None = None
) -> tuple[tuple[Any, ...], Iterator[Any]] | None:
    """Find a nested one-shot iterator without advancing it."""
    if isinstance(value, Iterator):
        return parts, value
    if _active is None:
        _active = set()

    if isinstance(value, Mapping):
        identity = id(value)
        if identity in _active:
            return None
        _active.add(identity)
        try:
            for key, item in value.items():
                found = _find_iterator(item, (*parts, key), _active)
                if found is not None:
                    return found
        finally:
            _active.remove(identity)
        return None

    if isinstance(value, (list, tuple, set, frozenset, deque, range, array, UserList, KeysView, ValuesView, ItemsView)):
        identity = id(value)
        if identity in _active:
            return None
        _active.add(identity)
        try:
            for index, item in enumerate(value):
                found = _find_iterator(item, (*parts, index), _active)
                if found is not None:
                    return found
        finally:
            _active.remove(identity)
        return None

    if is_dataclass(value) and not isinstance(value, type):
        identity = id(value)
        if identity in _active:
            return None
        _active.add(identity)
        try:
            for field in fields(value):
                found = _find_iterator(getattr(value, field.name), (*parts, field.name), _active)
                if found is not None:
                    return found
        finally:
            _active.remove(identity)
    return None


def _find_unsupported_value(
    value: Any, parts: tuple[Any, ...], _active: set[int] | None = None
) -> tuple[tuple[Any, ...], Any] | None:
    """Find the first value that the OpenAPI JSON encoder cannot encode."""
    # The encoder consumes one-shot iterators. They must be normalized by the
    # caller and that normalized copy retained for rendering; a diagnostic
    # scan must never advance a request-facing iterator.
    if isinstance(value, Iterator):
        return parts, value

    if _active is None:
        _active = set()

    if isinstance(value, Mapping):
        identity = id(value)
        if identity in _active:
            return parts, value
        _active.add(identity)
        try:
            for key, item in value.items():
                try:
                    _json.encode({key: None})
                except (TypeError, ValueError, RecursionError, msgspec.EncodeError):
                    return parts, key
                found = _find_unsupported_value(item, (*parts, key), _active)
                if found is not None:
                    return found
        finally:
            _active.remove(identity)
        return None

    if isinstance(value, (list, tuple, set, frozenset, deque, range, array, UserList, KeysView, ValuesView, ItemsView)):
        identity = id(value)
        if identity in _active:
            return parts, value
        _active.add(identity)
        try:
            for index, item in enumerate(value):
                found = _find_unsupported_value(item, (*parts, index), _active)
                if found is not None:
                    return found
        finally:
            _active.remove(identity)
        return None

    if is_dataclass(value) and not isinstance(value, type):
        identity = id(value)
        if identity in _active:
            return parts, value
        _active.add(identity)
        try:
            for field in fields(value):
                field_value = getattr(value, field.name)
                if field_value is msgspec.UNSET:
                    continue
                found = _find_unsupported_value(field_value, (*parts, field.name), _active)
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
