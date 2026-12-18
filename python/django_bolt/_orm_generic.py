"""Obtain a GenericRelation discriminator without doing I/O during eligibility.

GenericRelation.get_extra_restriction() uses ContentType.objects.get_for_model().
An empty cache can cause a SELECT and even an INSERT. Only a verified worker
statement can request one, after Rust has accepted the complete SQL.
"""

from __future__ import annotations

import sys
from asyncio.events import _get_running_loop
from contextvars import ContextVar
from inspect import getattr_static
from types import FunctionType, GetSetDescriptorType, ModuleType

from django.conf import LazySettings, Settings, UserSettingsHolder, global_settings, settings
from django.db import DEFAULT_DB_ALIAS, connections, models, router
from django.db.models.base import ModelBase
from django.db.models.manager import ManagerDescriptor
from django.db.models.options import Options
from django.db.models.query_utils import DeferredAttribute, PathInfo
from django.db.utils import ConnectionRouter
from django.utils.datastructures import ImmutableList
from django.utils.functional import cached_property

from . import _core, _orm_contrib
from ._orm_hooks import CLASS_METADATA, django_hooks, stock

_PACKAGE = "django.contrib.contenttypes."
_MISSING = object()
_preview = ContextVar("bolt_generic_joins", default=None)
_ACCESS = ("__getattribute__", "__getattr__")
_RELATION = (*_ACCESS, "get_extra_restriction", "get_content_type")
_MANAGER = (*_ACCESS, "db", "_get_opts", "_get_from_cache", "get_for_model")
_COPY_HOOKS = ("__copy__", "__getstate__", "__setstate__", "__reduce__", "__reduce_ex__")
_HOOKS = _core._OrmGuard(
    (
        *django_hooks((ManagerDescriptor, DeferredAttribute), ("__get__",)).values(),
        *django_hooks((ConnectionRouter,), ("db_for_read",)).values(),
        *django_hooks((models.ForeignKey,), ("get_col", "get_lookup", "get_db_prep_value")).values(),
    )
)


def _has_read_route(instance):
    """A router can implement migration or relation checks alone.

    Require a plain dictionary and no possible db_for_read handler. Never
    instantiate a lazy router or access a descriptor to check for a method.
    """
    cls = type(instance)
    if type(cls) is not type:
        return True
    for base in cls.__mro__[:-1]:
        attrs = vars(base)
        if (
            "db_for_read" in attrs
            or "__getattribute__" in attrs
            or "__getattr__" in attrs
            or ("__dict__" in attrs and type(attrs["__dict__"]) is not GetSetDescriptorType)
        ):
            return True
    try:
        data = object.__getattribute__(instance, "__dict__")
    except (AttributeError, TypeError):
        return True
    return type(data) is not dict or "db_for_read" in data


def _empty_router_source():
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


def _manager(opts, original):
    data = vars(opts)
    if "managers_map" in data:
        mapping = data["managers_map"]
        return mapping.get("objects") if type(mapping) is dict else None
    # The app registry can have built the managers but not their name
    # index. Read the sole manager without populating that index ourselves.
    descriptor = vars(Options).get("managers_map")
    if type(descriptor) is not cached_property or not stock("managers_map", vars(descriptor).get("func")):
        return None
    if "managers" in data:
        managers = data["managers"]
        if type(managers) is ImmutableList and tuple.__len__(managers) == 1:
            return tuple.__getitem__(managers, 0)
        return None
    # App registry invalidation can leave both caches empty. Options.managers
    # will copy the declared manager when Django next binds the descriptor.
    # Validate that declaration without doing the copy during eligibility.
    descriptor = vars(Options).get("managers")
    local = data.get("local_managers")
    if (
        type(descriptor) is cached_property
        and stock("managers", vars(descriptor).get("func"))
        and type(local) is list
        and len(local) == 1
        and local[0] is original
        and _orm_contrib.standard(type(original), "models", ("ContentTypeManager",), _COPY_HOOKS, package=_PACKAGE)
    ):
        return original
    return None


def _cached_id(model, content_type):
    """Follow the default manager's existing cache without binding any descriptor."""
    if (
        type(router) is not ConnectionRouter
        or "db_for_read" in vars(router)
        or type(routes := vars(ConnectionRouter).get("routers")) is not cached_property
    ):
        return None
    routers = vars(router).get("routers", _MISSING)
    if routers is _MISSING:
        # str(query) can precede the first QuerySet.db access. Keep both
        # router initialization and the lookup on the worker in that case.
        if not stock("routers", vars(routes).get("func")) or not _empty_router_source():
            return None
    elif type(routers) is not list or (routers and any(_has_read_route(item) for item in routers)):
        return None
    if (
        type(descriptor := vars(content_type).get("objects")) is not ManagerDescriptor
        or type(vars(content_type).get("id")) is not DeferredAttribute
        or "pk" in vars(content_type)
        or type(opts := vars(content_type).get("_meta")) is not Options
    ):
        return None
    original = vars(descriptor).get("manager")
    manager = _manager(opts, original)
    if (
        not _orm_contrib.standard(type(manager), "models", ("ContentTypeManager",), _MANAGER, package=_PACKAGE)
        or type(original) is not type(manager)
        or type(name := vars(original).get("name")) is not str
        or name != "objects"
    ):
        return None
    data = vars(manager)
    if (
        data.get("model") is not content_type
        or type(data.get("name")) is not str
        or data["name"] != "objects"
        or data.get("_db") is not None
        or type(data.get("_hints")) is not dict
        or data["_hints"]
        or any(name in data for name in _MANAGER)
        or type(cache := data.get("_cache")) is not dict
        or type(model) is not ModelBase
        or type(opts := vars(model).get("_meta")) is not Options
        or type(opts.app_label) is not str
        or type(opts.model_name) is not str
    ):
        return None
    # Let the worker bind the declaration after Rust accepts the complete
    # statement, even if the declaration already has a populated cache.
    if manager is original and any(name in data for name in _COPY_HOOKS):
        return None
    if manager is original or routers is _MISSING:
        return _MISSING
    entries = cache.get(DEFAULT_DB_ALIAS, _MISSING)
    if entries is _MISSING:
        return _MISSING
    if type(entries) is not dict:
        return None
    record = entries.get((opts.app_label, opts.model_name), _MISSING)
    if record is _MISSING:
        return _MISSING
    if type(record) is not content_type:
        return None
    pk = vars(record).get("id")
    return pk if type(pk) is int else None


def _generic_field(cls, source):
    """Permit form-only customizations after the relation has been resolved."""
    base = vars(source).get("GenericRelation")
    if type(cls) is not type or type(base) is not type:
        return False
    if cls is not base:
        if cls.__bases__ != (base,):
            return False
        for key, value in vars(cls).items():
            if key in CLASS_METADATA:
                continue
            if (
                key not in ("__init__", "formfield", "save_form_data", "value_from_object")
                or type(value) is not FunctionType
            ):
                return False
    return _orm_contrib.standard(base, "fields", ("GenericRelation",), _RELATION, package=_PACKAGE)


def content_type_join(relation, *, deferred=None):
    """Return the discriminator side, field and cached ID or a worker parameter."""
    if not _HOOKS.unchanged():
        return None
    source = sys.modules.get(_PACKAGE + "fields")
    if type(source) is not ModuleType or type(content_type := vars(source).get("ContentType")) is not ModelBase:
        return None
    forward = type(relation) is vars(source).get("GenericRel")
    if forward and not _orm_contrib.standard(type(relation), "fields", ("GenericRel",), _RELATION, package=_PACKAGE):
        return None
    field = vars(relation).get("field") if forward else relation
    if not _generic_field(type(field), source):
        return None
    data = vars(field)
    if (
        type(remote := data.get("remote_field")) is not vars(source).get("GenericRel")
        or (forward and remote is not relation)
        or vars(remote).get("field") is not field
        or any(name in data or name in vars(remote) for name in _RELATION)
        or type(data.get("for_concrete_model")) is not bool
        or type(owner := data.get("model")) is not ModelBase
        or type(opts := vars(owner).get("_meta")) is not Options
        or type(target := vars(remote).get("model")) is not ModelBase
        or type(target_opts := vars(target).get("_meta")) is not Options
        or type(fields := vars(target_opts).get("_forward_fields_map")) is not dict
        or type(name := data.get("content_type_field_name")) is not str
        or type(column := fields.get(name)) is not models.ForeignKey
        or type(column.remote_field) is not models.ForeignKey.rel_class
        or column.remote_field.model is not content_type
    ):
        return None
    pk = _cached_id(opts.concrete_model if data["for_concrete_model"] else owner, content_type)
    if pk is _MISSING:
        if deferred is not None:
            pk = deferred.fields.get(id(field))
            if pk is not None:
                deferred.live[id(field)] = pk
        elif (preview := _preview.get()) is not None:
            if id(field) not in preview.fields:
                preview.fields[id(field)] = _ContentTypeID(field)
        else:
            return None
    return (forward, column, pk) if pk is not None else None


class _ContentTypeID:
    """One occurrence may supply several parameters and SELECT metadata."""

    __slots__ = ("field", "pk")

    def __init__(self, field):
        self.field = field
        self.pk = _MISSING

    def resolve(self):
        if self.pk is _MISSING:
            self.pk = self.field.get_content_type().pk
        return self.pk


def worker_filter():
    """A filtered JOIN can also need its owner without a content type lookup."""
    if (bindings := _preview.get()) is None:
        return False
    bindings.filtered = True
    return True


class DeferredContentTypes:
    """Bind on the owning thread using the relation's own database routing."""

    def __init__(self):
        self.fields = {}
        self.live = {}
        self.filtered = False

    def accepts(self, compiler):
        from ._orm_eligibility import can_compile  # noqa: PLC0415

        db = compiler.connection
        if _PACKAGE + "fields" not in sys.modules:
            relations = vars(compiler.query).get("_filtered_relations")
            if type(relations) is not dict or not relations:
                return False
        if (
            _get_running_loop() is not None
            or type(db.alias) is not str
            or db.alias not in connections
            or db is not connections[db.alias]
            or (compiler.using is not None and (type(compiler.using) is not str or compiler.using != db.alias))
        ):
            return False
        # The ordinary walk also visits nested queries and late ordering
        # paths. Never call the manager while deciding which ones are safe.
        token = _preview.set(self)
        try:
            return can_compile(compiler, leased=True) and (self.filtered or bool(self.fields))
        finally:
            _preview.reset(token)

    def join(self, relation):
        from ._orm_eligibility import generic_join  # noqa: PLC0415

        return generic_join(relation, deferred=self)

    def resolve(self):
        # Only JOINs reached by the renderer request an ID. Like Django,
        # process them even if a later predicate makes the query empty.
        for item in self.live.values():
            item.resolve()

    @staticmethod
    def _replace(pair):
        sql, params = pair
        if not any(type(p) is _ContentTypeID for p in params):
            return pair
        return sql, type(params)(p.pk if type(p) is _ContentTypeID else p for p in params)

    def bind(self, compiler, statement):
        # A native decline must not cause a cache lookup. Once the manager
        # is called, propagate its errors without falling back and replaying it.
        if statement is None or not self.live:
            return statement
        self.resolve()
        result = self._replace(statement)
        for index, (expr, pair, alias) in enumerate(compiler.select or ()):
            if (bound := self._replace(pair)) is not pair:
                compiler.select[index] = (expr, bound, alias)
        return result


_PATH_HOOKS = (
    *_RELATION,
    "path_infos",
    "reverse_path_infos",
    "get_path_info",
    "get_reverse_path_info",
    "get_joining_fields",
    "get_reverse_joining_fields",
    "resolve_related_fields",
    "_get_path_info_with_parent",
)


def ordering_path(relation, reverse):
    """Validate a pending generic ordering path before Query.setup_joins()."""
    field = vars(relation)["field"] if reverse else relation
    data = vars(field)
    remote = data["remote_field"]
    if not (
        _orm_contrib.standard(type(field), "fields", ("GenericRelation",), _PATH_HOOKS, package=_PACKAGE)
        and _orm_contrib.standard(type(remote), "fields", ("GenericRel",), _PATH_HOOKS, package=_PACKAGE)
    ):
        return None
    owner = data["model"]._meta
    child = vars(remote)["model"]._meta
    if (
        any(name in data or name in vars(remote) for name in _PATH_HOOKS if not name.endswith("path_infos"))
        or type(name := data.get("object_id_field_name")) is not str
        or type(columns := vars(child).get("_forward_fields_map")) is not dict
        or (object_id := columns.get(name)) is None
    ):
        return None
    start, end, join = (child, owner, field) if reverse else (owner, child, remote)
    if (paths := vars(relation).get("path_infos")) is not None and (
        type(paths) is not list
        or len(paths) != 1
        or type(path := paths[0]) is not PathInfo
        or path.from_opts is not start
        or path.to_opts is not end
        or path.join_field is not join
        or type(path.target_fields) is not tuple
        or len(path.target_fields) != 1
        or path.target_fields[0] is not end.pk
    ):
        return None
    return start, end, object_id
