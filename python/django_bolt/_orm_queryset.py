"""Eligibility checks for Django's standard query behavior, including public helpers."""

from __future__ import annotations

from typing import Any

from django.db.models import Field, Manager, QuerySet
from django.db.models.sql.query import Query

# Python adds class metadata even when a subclass defines no methods.
# Copying a manager can cache __slotnames__ before or after Bolt loads.
_METADATA = {"__module__", "__doc__", "__annotations__", "__firstlineno__", "__static_attributes__", "__slotnames__"}
_QUERYSET_API = frozenset(dir(QuerySet)) - _METADATA
_MANAGER_API = frozenset(dir(Manager)) - _METADATA - {"creation_counter", "auto_created", "use_in_migrations"}


def _adds_helpers_only(cls: type, parent: type, api: frozenset[str]) -> bool:
    """Inspect definitions without invoking descriptors or caching a mutable class."""
    if type(cls) is not type or not issubclass(cls, parent):
        return False
    for base in cls.__mro__:
        if base is parent:
            break
        for name, value in vars(base).items():
            if parent is Manager and name == "_queryset_class":
                # A property here could run arbitrary code on attribute lookup.
                if type(value) is not type:
                    return False
                continue
            if name == "model" or name in api or (name.startswith("_") and not name.startswith("__")):
                return False
    return True


def standard_queryset(qs: QuerySet) -> bool:
    """Permit additional public helpers, never replacements for Django methods or state."""
    cls = type(qs)
    return (cls is QuerySet or _adds_helpers_only(cls, QuerySet, _QUERYSET_API)) and _QUERYSET_API.isdisjoint(vars(qs))


def standard_manager(manager: Manager) -> bool:
    """Recognize ordinary managers, including QuerySet.as_manager() and Manager.from_queryset()."""
    cls = type(manager)
    if cls is not Manager and not _adds_helpers_only(cls, Manager, _MANAGER_API):
        return False
    if not _MANAGER_API.isdisjoint(vars(manager)):
        return False
    query_cls = manager._queryset_class
    return query_cls is QuerySet or _adds_helpers_only(query_cls, QuerySet, _QUERYSET_API)


def add_local_lookup(query: Query, field: Field, value: Any, lookup: str = "") -> None:
    """Add one validated local condition to a private query with no joins."""
    alias = query.get_initial_alias()
    query._lookup_joins = [alias]
    query.used_aliases.add(alias)
    # Django resolves the lookup, prepares the value and handles NULL.
    condition = query.build_lookup([lookup] if lookup else [], query._get_col(field, field, alias), value)
    query.where.add(condition, "AND")
