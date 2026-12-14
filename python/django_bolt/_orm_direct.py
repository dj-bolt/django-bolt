"""Use Bolt's async adapters for standard Django calls passed to sync_to_async."""

from __future__ import annotations

import functools
from inspect import Signature, getattr_static, iscoroutinefunction, signature
from types import FunctionType, MethodType
from typing import Any, NamedTuple

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import DEFAULT_DB_ALIAS, connections, router
from django.db.models import Manager, Model, QuerySet, prefetch_related_objects
from django.db.models.base import ModelBase, ModelState
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init, pre_init
from django.db.models.sql import Query

from . import _orm_native, async_orm
from ._orm_eligibility import can_compile_query, safe_filters, safe_value
from ._orm_queryset import standard_manager, standard_queryset

MISS = object()
_get_queryset = Manager.get_queryset
_proxy = getattr(Manager.get, "__code__", None)
_placeholder = getattr(functools, "Placeholder", None)
_fetch = QuerySet._fetch_all
_iter = QuerySet.__iter__
_len = QuerySet.__len__
_bool = QuerySet.__bool__
_evaluation = {_iter: iter, _len: len, _bool: bool}
_hooks = frozenset(
    {
        "__init__",
        "__new__",
        "__getattr__",
        "_prefetched_objects_cache",
        "get_deferred_fields",
        "__getattribute__",
        "__setattr__",
        "__dict__",
        "from_db",
        "pk",
        "_is_pk_set",
        "_state",
    }
)


class _Adapter(NamedTuple):
    owner: type
    sync: FunctionType
    asynchronous: FunctionType
    params: Signature
    write: bool


_adapters: dict[FunctionType, _Adapter] = {}


def configure() -> None:
    """Pair installed adapters with the exact Django functions they implement."""
    global _adapters
    adapters = {}
    for owner in (QuerySet, Model):
        for name, method in vars(owner).items():
            if (
                name.startswith("_")
                or type(method) is not FunctionType
                or method.__name__ != name
                or method.__module__ != owner.__module__
                or hasattr(method, "__wrapped__")
            ):
                continue
            native = vars(owner).get(f"a{name}")
            if owner is QuerySet and name == "explain":
                native = _explain
            elif owner is Model and name == "refresh_from_db":
                native = _refresh
            elif (
                type(native) is not FunctionType
                or not (native.__module__ or "").startswith("django_bolt.")
                or hasattr(native, "__wrapped__")
                or not iscoroutinefunction(native)
            ):
                continue
            adapter = _Adapter(owner, method, native, signature(method), getattr(method, "alters_data", False))
            adapters[method] = adapter
            if owner is QuerySet:
                proxy = getattr(Manager, name, None)
                if (
                    type(proxy) is FunctionType
                    and proxy.__code__ is _proxy
                    and getattr(proxy, "__wrapped__", None) is method
                ):
                    adapters[proxy] = adapter._replace(owner=Manager)
    _adapters = adapters


def _has_routers() -> bool:
    # Don't instantiate a router just to test eligibility.
    return bool(settings.DATABASE_ROUTERS or vars(router).get("routers") or router._routers)


def _postgres(alias: str | None, default: str | None = None) -> bool:
    if alias is None:
        if _has_routers():
            return False
        alias = default if default is not None else DEFAULT_DB_ALIAS
    return type(alias) is str and connections.settings.get(alias, {}).get("ENGINE") == "django.db.backends.postgresql"


def _plain_model(model: type) -> bool:
    if type(model) is not ModelBase:
        return False
    for base in model.__mro__:
        if base is Model:
            return True
        if not _hooks.isdisjoint(vars(base)):
            return False
    return False


def _plain_row(obj: Model, model: type) -> bool:
    if type(obj) is not model:
        return False
    data = vars(obj)
    return type(data.get("_state")) is ModelState and all(
        field.attname in data and safe_value(data[field.attname]) for field in model._meta.concrete_fields
    )


def _can_build(model: type, related: Any = False, depth: int = 0) -> bool:
    """Check constructors and signals for all rows that select_related can build."""
    if not _plain_model(model) or pre_init.has_listeners(model) or post_init.has_listeners(model):
        return False
    if related is True and depth > 0:
        return all(
            _can_build(field.related_model, True, depth - 1)
            for field in model._meta.local_fields
            if field.is_relation and not field.null
        )
    if type(related) is dict:
        return all(_can_build(model._meta.get_field(name).related_model, child) for name, child in related.items())
    return True


def _can_prefetch(root: type, lookups: tuple) -> bool:
    for path in lookups:
        if type(path) is not str or _has_routers():
            return False
        model = root
        for name in path.split("__"):
            try:
                field = model._meta.get_field(name)
            except FieldDoesNotExist:
                return False
            if type(field).__module__ not in (
                "django.db.models.fields.related",
                "django.db.models.fields.reverse_related",
            ):
                return False
            if type(getattr_static(model, name, None)).__module__ != "django.db.models.fields.related_descriptors":
                return False
            model = field.related_model
            if (
                not _can_build(model)
                or not standard_manager(model._default_manager)
                or not standard_manager(model._base_manager)
                or not can_compile_query(Query(model))
            ):
                return False
    return True


def _eligible(qs: QuerySet, *, rows: bool = True) -> bool:
    # Inspect the stored query. Reading qs.query can run a deferred filter.
    if (
        not standard_queryset(qs)
        or qs._deferred_filter is not None
        or not _postgres(qs._db)
        or (qs._result_cache is not None and type(qs._result_cache) is not list)
    ):
        return False
    if _orm_native.is_plan(qs):
        if rows and qs._iterable_class is ModelIterable and not _can_prefetch(qs.model, qs._prefetch_related_lookups):
            return False
        return _orm_native.direct(qs, rows)
    if not can_compile_query(qs._query):
        return False
    if rows and qs._iterable_class is ModelIterable:
        return _can_build(qs.model, qs._query.select_related, qs._query.max_depth) and _can_prefetch(
            qs.model, qs._prefetch_related_lookups
        )
    return True


class _LoadedRow:
    """Supply the fetched row to Django. Django updates the model and relation caches."""

    __slots__ = ("row",)

    def __init__(self, row):
        self.row = row

    def filter(self, **kwargs):
        return self

    def only(self, *fields):
        return self

    def get(self):
        return self.row


async def _refresh(obj, using=None, fields=None, from_queryset=None):
    model = type(obj)
    data = vars(obj)
    if (
        _has_routers()
        or model._meta.private_fields
        or model._meta.pk.attname not in data
        or not safe_filters(model, (), {"pk": data[model._meta.pk.attname]})
        or type(data.get("_prefetched_objects_cache", {})) is not dict
    ):
        return MISS
    if from_queryset is None:
        manager = model._base_manager
        if not standard_manager(manager):
            return MISS
        qs = manager.db_manager(using or obj._state.db, hints={"instance": obj}).get_queryset()
    else:
        if not standard_queryset(from_queryset) or from_queryset.model is not model:
            return MISS
        qs = from_queryset if using is None else from_queryset.using(using)
    if not _eligible(qs) or qs._iterable_class is not ModelIterable:
        return MISS
    if fields is not None:
        if (
            type(fields) not in (tuple, list, set, frozenset)
            or not fields
            or any(
                type(name) is not str or "__" in name or name in data.get("_prefetched_objects_cache", ())
                for name in fields
            )
        ):
            return MISS
        qs = qs.only(*fields)
    else:
        obj._prefetched_objects_cache = {}
        if obj.get_deferred_fields():
            qs = qs.only(*(field.attname for field in model._meta.concrete_fields if field.attname in data))
    row = await qs.filter(pk=obj.pk).aget()
    return Model.refresh_from_db(obj, fields=fields, from_queryset=_LoadedRow(row))


async def _prefetch(objects, lookups):
    if type(objects) not in (list, tuple) or not objects:
        return MISS
    model = type(objects[0])
    if (
        not _plain_model(model)
        or not can_compile_query(Query(model))
        or not _can_prefetch(model, lookups)
        or not all(_plain_row(obj, model) and _postgres(obj._state.db) for obj in objects)
    ):
        return MISS
    return await async_orm._prefetch(objects, lookups)


async def _explain(qs: QuerySet, /, **options: Any) -> Any:
    """Use Django to validate EXPLAIN options and format the returned plan."""
    pool = async_orm._pool_of_queryset(qs)
    if pool is None:
        return MISS
    ops = connections[pool.alias].ops
    if "compiler" in vars(ops):
        return MISS
    try:
        return async_orm._to_the_statement(qs, pool.alias, ops, QuerySet.explain, (), options)
    except async_orm._Reached as reached:
        compiler = reached.compiler
    rows = await async_orm._rows(pool, compiler)
    if rows is None:
        return MISS
    compiler.execute_sql = lambda: (rows,)
    return "\n".join(compiler.explain_query())


async def direct(func: Any, args: tuple, kwargs: dict, *, writes: bool) -> Any:
    """Return MISS before execution when Django must run the original sync call."""
    if type(func) is functools.partial:
        if (_placeholder is not None and any(arg is _placeholder for arg in func.args)) or any(
            type(name) is not str for name in func.keywords
        ):
            return MISS
        args = func.args + args
        kwargs = func.keywords | kwargs
        func = func.func
    if func is prefetch_related_objects and args and not kwargs:
        return await _prefetch(args[0], args[1:])
    if type(func) is MethodType and not args and type(func.__func__) is FunctionType:
        evaluate = _evaluation.get(func.__func__)
        if evaluate is not None:
            args, func = (func.__self__,), evaluate
    elif type(func) is FunctionType:
        func = _evaluation.get(func, func)
    if func is list or func is tuple or func is len or func is bool or func is iter:
        if (
            len(args) != 1
            or kwargs
            or QuerySet._fetch_all is not _fetch
            or QuerySet.__iter__ is not _iter
            or QuerySet.__len__ is not _len
            or QuerySet.__bool__ is not _bool
            or not standard_queryset(args[0])
        ):
            return MISS
        qs = args[0]
        cached = qs._result_cache
        if cached is not None:
            # Django uses these rows directly. A method such as get() can still clone the query.
            if (
                type(cached) is not list
                or not _postgres(qs._db)
                or type(qs._prefetch_related_lookups) is not tuple
                or (qs._prefetch_related_lookups and qs._prefetch_done is not True)
            ):
                return MISS
            return func(cached)
        if not _eligible(qs) or not await async_orm.load(qs):
            return MISS
        return func(qs._result_cache)

    if type(func) is MethodType and type(func.__func__) is FunctionType:
        adapter = _adapters.get(func.__func__)
        receiver = func.__self__
    elif type(func) is FunctionType and args and (adapter := _adapters.get(func)) is not None:
        receiver, args = args[0], args[1:]
    else:
        return MISS
    if adapter is None or (adapter.write and not writes):
        return MISS
    name = adapter.sync.__name__

    # Keep Django's argument errors and never consume a lazy input to test it.
    try:
        values = adapter.params.bind(receiver, *args, **kwargs).arguments
    except TypeError:
        return MISS
    del values["self"]
    if adapter.owner is Manager:
        if not standard_manager(receiver) or type(receiver).get_queryset is not _get_queryset:
            return MISS
        receiver = receiver.get_queryset()
    if adapter.owner is Model:
        model = type(receiver)
        if (
            (name == "save" and args)
            or not _plain_model(model)
            or getattr(model, name) is not adapter.sync
            or type(vars(receiver).get("_state")) is not ModelState
            or not _postgres(values.get("using"), receiver._state.db)
        ):
            return MISS
        if adapter.asynchronous is _refresh:
            return await _refresh(receiver, **values)
        if not _plain_row(receiver, model):
            return MISS
    elif vars(QuerySet).get(name) is not adapter.sync or not _eligible(
        receiver, rows=name not in ("aggregate", "count", "exists", "explain")
    ):
        return MISS

    if name in ("get", "get_or_create", "update_or_create"):
        if not safe_filters(receiver.model, values.pop("args", ()), values.pop("kwargs", {})):
            return MISS
    elif name in ("bulk_create", "bulk_update"):
        objects = values.pop("objs")
        if type(objects) not in (tuple, list) or not all(_plain_row(obj, receiver.model) for obj in objects):
            return MISS
    elif name == "contains" and not _plain_row(values.pop("obj"), receiver.model):
        return MISS
    if values and not safe_value(values):
        return MISS
    return await adapter.asynchronous(receiver, *args, **kwargs)
