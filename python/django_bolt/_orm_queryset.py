"""Eligibility checks for Django's standard query behavior, including helper methods."""

from __future__ import annotations

from inspect import getattr_static
from types import FunctionType, GetSetDescriptorType
from typing import Any

from django.conf import LazySettings, Settings, UserSettingsHolder, global_settings, settings
from django.db import router
from django.db.models import Field, Manager, QuerySet
from django.db.models.sql.query import Query
from django.db.utils import ConnectionRouter
from django.utils.functional import cached_property

from . import _core
from ._orm_hooks import CLASS_METADATA, constants, django_hooks, original

_QUERYSET_API = frozenset(dir(QuerySet)) - CLASS_METADATA
_MANAGER_API = frozenset(dir(Manager)) - CLASS_METADATA - {"creation_counter", "auto_created", "use_in_migrations"}
_MISSING = object()
_RUNTIME_ROUTES = ("db_for_read", "db_for_write", "allow_relation")
_standard_routing = _core._OrmGuard(
    (
        *django_hooks((ConnectionRouter,), (*_RUNTIME_ROUTES, "__getattribute__", "__getattr__")).values(),
        constants(ConnectionRouter, routers=original(ConnectionRouter, "routers", cached_property)),
    )
).unchanged


def empty_router_source():
    """Inspect the first read's router list without instantiating a router."""
    configured = getattr_static(router, "_routers", _MISSING)
    if configured is None:
        if type(settings) is not LazySettings:
            return False
        configured = getattr_static(settings, "DATABASE_ROUTERS", _MISSING)
        if configured is _MISSING:
            wrapped = getattr_static(settings, "_wrapped", None)
            if type(wrapped) not in (Settings, UserSettingsHolder):
                return False
            configured = getattr_static(wrapped, "DATABASE_ROUTERS", _MISSING)
            if (
                configured is _MISSING
                and type(wrapped) is UserSettingsHolder
                and getattr_static(wrapped, "default_settings", None) is global_settings
            ):
                configured = vars(global_settings).get("DATABASE_ROUTERS")
    return type(configured) in (list, tuple) and not configured


def router_instance_hooks(data: dict, hooks: tuple[str, ...]) -> bool:
    """Inspect keys before any lookup that could invoke a custom comparison."""
    if type(data) is not dict:
        return True
    # This loop also runs on every read with no configured routers.
    for name in data:  # noqa: SIM110 - avoid a generator for each query
        if type(name) is not str or name in hooks:
            return True
    return False


def has_router_hooks(instance: object, hooks: tuple[str, ...]) -> bool:
    """Check the router that Django initialized without calling application code.

    A router can govern migrations alone. Check its class and instance on
    each call. Let Django handle dynamic lookups and custom dictionaries.
    """
    cls = type(instance)
    if type(cls) is not type:
        return True
    for base in cls.__mro__:
        if base is object:
            break
        attrs = vars(base)
        for name in attrs:
            if type(name) is not str or name in hooks or name in ("__getattribute__", "__getattr__"):
                return True
        if "__dict__" in attrs:
            descriptor = attrs["__dict__"]
            if (
                type(descriptor) is not GetSetDescriptorType
                or descriptor.__objclass__ is not base
                or descriptor.__name__ != "__dict__"
            ):
                return True
    try:
        data = object.__getattribute__(instance, "__dict__")
    except (AttributeError, TypeError):
        return True
    return router_instance_hooks(data, hooks)


def has_routers() -> bool:
    """Detect live routing overrides without instantiating a router."""
    if type(router) is not ConnectionRouter or not _standard_routing():
        return True
    data = router.__dict__
    if router_instance_hooks(data, _RUNTIME_ROUTES):
        return True
    routers = data.get("routers", _MISSING)
    if routers is _MISSING:
        return not empty_router_source()
    if type(routers) is not list:
        return True
    if not routers:
        return False
    return any(has_router_hooks(item, _RUNTIME_ROUTES) for item in routers)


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
            if name == "model" or name in api:
                return False
            # Managers such as Django's UserManager have private helpers.
            # Keep private state, descriptors and Python protocol hooks out.
            if (
                name.startswith("_")
                and name not in CLASS_METADATA
                and (name.startswith("__") or type(value) is not FunctionType)
            ):
                return False
    return True


def standard_queryset(qs: QuerySet) -> bool:
    """Permit helpers that leave Django methods and state unchanged."""
    cls = type(qs)
    return (
        (cls is QuerySet or _adds_helpers_only(cls, QuerySet, _QUERYSET_API))
        and type(data := vars(qs)) is dict
        and _QUERYSET_API.isdisjoint(data)
    )


def standard_manager(manager: Manager) -> bool:
    """Recognize ordinary managers, including QuerySet.as_manager() and Manager.from_queryset()."""
    cls = type(manager)
    if cls is not Manager and not _adds_helpers_only(cls, Manager, _MANAGER_API):
        return False
    if type(data := vars(manager)) is not dict or not _MANAGER_API.isdisjoint(data):
        return False
    query_cls = manager._queryset_class
    return query_cls is QuerySet or _adds_helpers_only(query_cls, QuerySet, _QUERYSET_API)


def add_local_lookup(query: Query, field: Field, value: Any, lookup: str = "") -> None:
    """Add one validated local condition to a private query with no joins."""
    alias = query.get_initial_alias()
    query._lookup_joins = [alias]
    query.used_aliases.add(alias)
    # Django resolves the lookup, prepares the value and handles NULL.
    condition = query.build_lookup(lookup.split("__") if lookup else [], query._get_col(field, field, alias), value)
    query.where.add(condition, "AND")
