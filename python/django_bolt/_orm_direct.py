"""Use Bolt's async adapters for standard Django calls passed to sync_to_async."""

from __future__ import annotations

import copyreg
import functools
from inspect import Signature, getattr_static, iscoroutinefunction, signature
from operator import getitem
from types import FunctionType, MethodType
from typing import Any, NamedTuple

from django.core.exceptions import FieldDoesNotExist
from django.db import DEFAULT_DB_ALIAS, connections, router
from django.db.models import ForeignKey, ForeignObject, Manager, Model, QuerySet, options, prefetch_related_objects
from django.db.models import query as django_query
from django.db.models.base import ModelBase, ModelState
from django.db.models.fields import related_descriptors
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
)
from django.db.models.options import Options
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init, pre_init
from django.db.models.sql import Query
from django.db.models.utils import AltersData
from django.utils.functional import cached_property

from . import _core, _orm_expressions, _orm_native, _orm_relations, _orm_root, _orm_rows, _orm_schema, async_orm
from ._orm_eligibility import (
    _filtered_target,
    _many_target,
    _reverse_related_model,
    can_compile_query,
    ordinary_options,
    safe_filters,
    safe_value,
)
from ._orm_hooks import constants, django_hooks, original, stock
from ._orm_queryset import has_routers, standard_manager, standard_queryset
from ._orm_rows import standard_iterator

MISS = object()
_get_queryset = Manager.get_queryset
_proxy = getattr(Manager.get, "__code__", None)
_placeholder = getattr(functools, "Placeholder", None)
_db = original(QuerySet, "db", property)
_getitem = original(QuerySet, "__getitem__")
_fetch = original(QuerySet, "_fetch_all")
_iter = original(QuerySet, "__iter__")
_len = original(QuerySet, "__len__")
_bool = original(QuerySet, "__bool__")
_methods = vars(QuerySet)
_standard_evaluation = _core._OrmGuard(
    (constants(_methods, _fetch_all=_fetch, __iter__=_iter, __len__=_len, __bool__=_bool),)
).unchanged
_standard_ordering = _core._OrmGuard(
    (
        constants(
            _methods,
            ordered=original(QuerySet, "ordered", property),
            _check_ordering_first_last_queryset_aggregation=original(
                QuerySet, "_check_ordering_first_last_queryset_aggregation"
            ),
        ),
    )
).unchanged
_evaluation = {_iter: iter, _len: len, _bool: bool, _fetch: _fetch, _getitem: getitem, _orm_native._slice: getitem}
_reads = frozenset(original(QuerySet, name) for name in ("get", "count", "exists", "first", "last"))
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


def _postgres(alias: str | None, default: str | None = None) -> bool:
    if alias is None:
        if has_routers():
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


def _can_build(model: type, related: Any = False, depth: int = 0, filtered=None) -> bool:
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
        for name, child in related.items():
            if filtered and name in filtered:
                # A filtered alias is assigned as a new model attribute by
                # RelatedPopulator. Avoid invoking an application's setter.
                if not _orm_expressions._safe_attributes(model, (name,)):
                    return False
                target = _filtered_target(model, name, filtered[name], set())
            else:
                target = model._meta.get_field(name).related_model
            if not _can_build(target, child):
                return False
    return True


def _can_prefetch(root: type, lookups: tuple) -> bool:
    for path in lookups:
        if type(path) is not str or has_routers():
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


# Both reverse FK and M2M managers extract keys through this static method.
_relation_values = vars(ForeignObject).get("get_instance_value_for_fields")
_related_hooks = _core._OrmGuard(
    (
        *django_hooks((ForeignKey,), ("is_cached", "set_cached_value", "cache_name")).values(),
        *django_hooks((ForwardManyToOneDescriptor,), ("__set__", "__getattribute__", "field")).values(),
        *django_hooks((Options,), ("get_ancestor_link",)).values(),
        constants(ForeignKey, ("get_instance_value_for_fields",)),
        constants(
            ForeignObject,
            get_instance_value_for_fields=_relation_values
            if type(_relation_values) is staticmethod
            and stock("get_instance_value_for_fields", _relation_values.__func__)
            else None,
        ),
        constants(vars(related_descriptors), router=router),
    )
).unchanged


_manager_state = ("__getattribute__", "__getattr__", "_db", "_hints", "model", "field", "instance", "core_filters")
_many_state = (
    "through",
    "related_val",
    "source_field_name",
    "target_field_name",
    "source_field",
    "target_field",
    "prefetch_cache_name",
)
_manager_hooks = _core._OrmGuard(
    (
        *django_hooks((Manager, AltersData), (*_manager_state, "get_queryset")).values(),
        *django_hooks((ForeignKey,), ("target_field",)).values(),
        *django_hooks(
            (QuerySet,), ("_add_hints", "using", "_avoid_cloning", "_enable_cloning", "_disable_cloning")
        ).values(),
        constants(vars(related_descriptors), connections=connections),
        constants(vars(ForeignKey), ("foreign_related_fields",)),
        constants(
            vars(ForeignObject),
            foreign_related_fields=original(ForeignObject, "foreign_related_fields", cached_property),
        ),
    )
).unchanged


_traverse = vars(related_descriptors).get("_traverse_ancestors")
_many_hooks = _core._OrmGuard(
    (
        *django_hooks((Manager, AltersData), _many_state).values(),
        *django_hooks((QuerySet,), ("_next_is_sticky",)).values(),
        constants(vars(related_descriptors), Manager=Manager),
        constants(vars(related_descriptors), _traverse_ancestors=_traverse)
        if stock("_traverse_ancestors", _traverse)
        else constants(vars(related_descriptors), ("_traverse_ancestors",)),
    )
).unchanged


def _many_manager(manager: Manager, data: dict, parent: Model) -> bool:
    """Check the generated many-to-many manager before Django probes its prefetch cache."""
    cls = type(manager)
    if (
        not _many_hooks()
        or not _orm_rows._model_guard.unchanged()
        or any(name in vars(cls) for name in _many_state)
        or getattr_static(manager, "get_prefetch_cache", None) is not original(cls, "get_prefetch_cache")
        or type(parent).__bases__ != (Model,)
        or "_meta" in vars(parent)
        or not ordinary_options(vars(type(parent)).get("_meta"))
        or type(cache := vars(parent).get("_prefetched_objects_cache", {})) is not dict
        or any(type(key) is not str for key in cache)
        or type(name := data.get("prefetch_cache_name")) is not str
        or type(descriptor := vars(type(parent)).get(name)) is not ManyToManyDescriptor
        or vars(descriptor).get("related_manager_cls") is not cls
        or _many_target(vars(descriptor).get("field")) is None
        or type(next(iter(data["core_filters"]))) is not str
        or not safe_value(next(iter(data["core_filters"].values())))
    ):
        return False
    return name not in cache or type(cache[name]) is QuerySet and standard_queryset(cache[name])


def _related_manager(manager: Manager, *, many=False) -> bool:
    """Check Django's generated manager before running its get_queryset()."""
    cls = type(manager)
    if (
        type(cls) is not type
        or len(cls.__bases__) != 2
        or cls.__bases__[0] is not Manager
        or cls.__bases__[1] is not AltersData
        or not _manager_hooks()
        or not _related_hooks()
        or not _orm_native._root_active.unchanged()
        or not _orm_native._constructor.unchanged()
        or not _orm_root.standard_filter()
        or has_routers()
        or any(name in vars(cls) for name in (*_manager_state, "__dict__"))
        or type(data := vars(manager)) is not dict
        or getattr_static(manager, "_queryset_class", None) is not QuerySet
        or any(
            getattr_static(manager, name, None) is not original(cls, name)
            for name in ("get_queryset", "_apply_rel_filters")
        )
    ):
        return False
    parent = data.get("instance")
    if (
        not _plain_model(type(parent))
        or type(model := data.get("model")) is not ModelBase
        or type(filters := data.get("core_filters")) is not dict
        or len(filters) != 1
        or type(hints := data.get("_hints")) is not dict
        or hints
        or type(state := vars(parent).get("_state")) is not ModelState
        or type(alias := vars(state).get("db")) is not str
        or ((db := data.get("_db")) is not None and (type(db) is not str or db != alias))
        or not _postgres(alias)
    ):
        return False
    if "field" not in data:
        return _many_manager(manager, data, parent)
    if (
        many
        or type(field := data.get("field")) is not ForeignKey
        or vars(field).get("model") is not model
        or type(name := vars(field).get("name")) is not str
        or next(iter(filters)) is not name
        or next(iter(filters.values())) is not parent
        or "_prefetched_objects_cache" in vars(parent)
        or _orm_relations.loaded_assignment(field, parent) is None
        or not (target := _orm_schema._target(field))
        or target[0] is not target[1].get("pk")
        or type(keys := vars(field).get("foreign_related_fields")) is not tuple
        or len(keys) != 1
        or keys[0] is not target[0]
    ):
        return False
    # Only the original class cached on Django's descriptor may enter the loop.
    accessor = vars(vars(field)["remote_field"]).get("accessor_name")
    return (
        type(accessor) is str
        and type(descriptor := vars(type(parent)).get(accessor)) is ReverseManyToOneDescriptor
        and vars(descriptor).get("field") is field
        and vars(descriptor).get("related_manager_cls") is cls
    )


_copy_hooks = (
    "__copy__",
    "__getstate__",
    "__setstate__",
    "__reduce__",
    "__reduce_ex__",
    "__getnewargs__",
    "__getnewargs_ex__",
)
_through_hooks = _core._OrmGuard(
    (
        *django_hooks(
            (Manager, AltersData), (*_copy_hooks, "db_manager", "__init__", "__setattr__", "_set_creation_counter")
        ).values(),
        *django_hooks((ForeignKey,), ("null", "db_constraint")).values(),
        constants(ModelBase, _base_manager=original(ModelBase, "_base_manager", property)),
        constants(Options, base_manager=original(Options, "base_manager", cached_property)),
        constants(vars(options), Manager=Manager),
    )
).unchanged


def _through_manager(model: type) -> bool:
    """Django can create the default base manager lazily. Never instantiate an application's manager."""
    if (
        not _through_hooks()
        or type(model) is not ModelBase
        or model.__bases__ != (Model,)
        or getattr_static(model, "mro", None) is not type.mro
        or not ordinary_options(opts := vars(model).get("_meta"))
        or vars(opts).get("model") is not model
        or vars(opts).get("base_manager_name") is not None
        or Manager in copyreg.dispatch_table
        or type(new := getattr_static(Manager, "__new__", None)) is not staticmethod
        or not stock("__new__", new.__func__)
        or getattr_static(Manager, "_queryset_class", None) is not QuerySet
        or type(proxy := getattr_static(Manager, "filter", None)) is not FunctionType
        or proxy.__code__ is not _proxy
        or getattr(proxy, "__wrapped__", None) is not original(QuerySet, "filter")
    ):
        return False
    return "base_manager" not in vars(opts) or (
        type(base := vars(opts)["base_manager"]) is Manager
        and vars(base).get("model") is model
        and getattr_static(base, "_queryset_class", None) is QuerySet
        and not any(name in vars(base) for name in _copy_hooks)
        and standard_manager(base)
    )


def _many_terminal(manager: Manager, method: FunctionType) -> QuerySet | None:
    """Django's generated count/exists can use the through model's base manager, unlike acount/aexists."""
    cls = type(manager)
    name = method.__name__
    if (
        not _related_manager(manager, many=True)
        or method is not original(cls, name)
        or getattr_static(manager, name, None) is not method
        or getattr_static(manager, "constrained_target", None) is not original(cls, "constrained_target", property)
    ):
        return None
    if (cached := manager.get_prefetch_cache()) is not None:
        # On a cache hit Django goes through the ordinary Manager proxy.
        proxy = getattr_static(Manager, name, None)
        if (
            type(proxy) is FunctionType
            and (adapter := _adapters.get(proxy)) is not None
            and adapter.owner is Manager
            and adapter.sync is _methods.get(name)
        ):
            return cached
        return None
    if (columns := _through_columns(manager)) is None:
        return None
    schema, left, right = columns
    if not schema.can_filter(((left, "exact"), (right, "isnull")) if manager.target_field.null else ((left, "exact"),)):
        return None
    return manager.constrained_target


def _through_columns(manager):
    """Check the manager's source snapshot and both live through-table foreign keys."""
    data = vars(manager)
    if (
        not _through_manager(model := data.get("through"))
        or getattr_static(connections[manager.instance._state.db].features, "supports_foreign_keys", None) is not True
        or type(target := data.get("target_field")) is not ForeignKey
        or getattr_static(target, "db_constraint", None) is not True
        or type(getattr_static(target, "null", None)) is not bool
        or type(source := data.get("source_field")) is not ForeignKey
        or type(source_name := data.get("source_field_name")) is not str
        or source_name is not vars(source).get("name")
        or type(target_name := data.get("target_field_name")) is not str
        or target_name is not vars(target).get("name")
        or type(keys := data.get("related_val")) is not tuple
        or len(keys) != 1
        or (value := _orm_relations.loaded_assignment(source, manager.instance)) is None
        or type(value) is not type(keys[0])
        or value != keys[0]
        or not (schema := _orm_schema.schema_for(model))
        or not schema.resolves_fields()
        or not schema.accepts(())
        or (left := _orm_relations._column(schema, source)) is None
        or (right := _orm_relations._column(schema, target)) is None
    ):
        return None
    return schema, left, right


def _many_filter(qs: QuerySet, name: str, value, owner) -> bool:
    """Leave Django's sticky through-table predicate on the original Query."""
    path, _, column = name.partition("__")
    if (
        not column
        or "__" in column
        or qs._sticky_filter is not False
        or qs._defer_next_filter is not False
        or not _plain_model(type(owner))
        or type(state := vars(owner).get("_state")) is not ModelState
        or type(alias := vars(state).get("db")) is not str
        or (qs._db is not None and (type(qs._db) is not str or qs._db != alias))
        or has_routers()
        or not _postgres(alias)
        or not _manager_hooks()
        or not (schema := _orm_schema.schema_for(qs.model))
        or not schema.resolves_fields()
        or _reverse_related_model(qs.model, path) is not type(owner)
    ):
        return False
    return _orm_relations.many_filter(schema, path, column, owner, value)


def _reverse_filter(qs: QuerySet, pending) -> bool:
    """Recognize a reverse manager's deferred equality without consuming the filter."""
    if (
        type(qs) is not QuerySet
        or type(qs.model) is not ModelBase
        or type(pending) is not tuple
        or len(pending) != 3
        or pending[0] is not False
        or type(pending[1]) is not tuple
        or pending[1]
        or type(terms := pending[2]) is not dict
        or len(terms) != 1
        or not _orm_native._root_active.unchanged()
        or not _orm_root.standard_filter()
        or not _related_hooks()
        or qs._result_cache is not None
        or qs._for_write is not False
        or qs._iterable_class is not ModelIterable
        or type(hints := qs._hints) is not dict
        or len(hints) != 1
        or type(known := qs._known_related_objects) is not dict
        or len(known) > 1
        or not _orm_root.untouched(qs._query, qs.model, sticky=not known)
    ):
        return False
    name, parent = next(iter(terms.items()))
    hint, owner = next(iter(hints.items()))
    if type(name) is not str or type(hint) is not str or hint != "instance":
        return False
    if not known:
        return _many_filter(qs, name, parent, owner)
    field, objects = next(iter(known.items()))
    if (
        owner is not parent
        or type(field) is not ForeignKey
        or type(objects) is not dict
        or len(objects) != 1
        or not _plain_model(type(parent))
        or (key := _orm_relations.loaded_assignment(field, parent)) is None
    ):
        return False
    # Django uses the live parent key in the WHERE and the original key
    # to populate the relation cache. Leave a changed parent to the worker.
    cached, value = next(iter(objects.items()))
    if (
        value is not parent
        or type(cached) is not type(key)
        or cached != key
        or type(state := vars(parent).get("_state")) is not ModelState
        or type(alias := vars(state).get("db")) is not str
        or (qs._db is not None and (type(qs._db) is not str or qs._db != alias))
        or has_routers()
        or not _postgres(alias)
        or type(descriptor := vars(qs.model).get(name)) is not ForwardManyToOneDescriptor
        or vars(descriptor).get("field") is not field
        or not (schema := _orm_schema.schema_for(qs.model))
        or not schema.resolves_fields()
        or not _orm_rows._plain(qs.model, schema.names)
    ):
        return False
    for index, (item, _, column, _) in enumerate(schema._fields):
        if item is field:
            return name == column[0] and schema.can_filter(((index, "exact"),))
    return False


def _key_lookup(model, name, lookup):
    """contains() and in_bulk() add their own lookup after direct dispatch."""
    if type(name) is not str or not (schema := _orm_schema.schema_for(model)) or not schema.resolves_fields():
        return False
    if name == "pk":
        index = _orm_relations._column(schema, schema._pk)
    else:
        index = next((i for i, (_, _, column, _) in enumerate(schema._fields) if name in column[:2]), None)
    return index is not None and schema.can_filter(((index, lookup),))


def _source(qs: QuerySet, *, related: bool = False) -> bool:
    # Inspect the stored query. Only Django's getter can apply its pending filter.
    return (
        standard_queryset(qs)
        and type(qs._prefetch_related_lookups) is tuple
        and _methods.get("db") is _db
        and (qs._result_cache is None or type(qs._result_cache) is list)
        and (
            _postgres(qs._db) if (pending := qs._deferred_filter) is None else related and _reverse_filter(qs, pending)
        )
    )


def _can_adapt(qs: QuerySet, *, rows: bool = True) -> bool:
    if _orm_native.is_plan(qs):
        if rows and qs._iterable_class is ModelIterable and not _can_prefetch(qs.model, qs._prefetch_related_lookups):
            return False
        return _orm_native.direct(qs, rows)
    query = qs._query
    if (rows and not standard_iterator(qs._iterable_class)) or not can_compile_query(query):
        return False
    if rows and qs._iterable_class is ModelIterable:
        # Django assigns each extra column to the model. A setter can query.
        return (
            _can_build(qs.model, query.select_related, query.max_depth, query._filtered_relations)
            and (not query.annotations or _orm_expressions._safe_attributes(qs.model, query.annotations))
            and (not query.extra or _orm_expressions._safe_attributes(qs.model, query.extra))
            and _can_prefetch(qs.model, qs._prefetch_related_lookups)
        )
    return True


async def _native_read(qs: QuerySet, method: str, kwargs: dict | None = None) -> Any:
    """Let native compilation validate the complete read once, including get() filters."""
    if (
        not _orm_native.is_plan(qs)
        or type(qs.model) is not ModelBase
        or qs._result_cache is not None
        or qs._prefetch_related_lookups
    ):
        return MISS
    if method in ("count", "exists"):
        database = async_orm._query_database(qs)
    elif standard_iterator(qs._iterable_class):
        database = async_orm._row_database(qs)
    else:
        return MISS
    # Preparing a new connection can await user code. Use the full preflight
    # on that first read and check the schema again after preparation.
    if database is None or database.pool.pg_version is None:
        return MISS
    result = await async_orm._native_select(qs, database, method, kwargs=kwargs)
    if result is async_orm._MISSING:
        return MISS
    if method == "get":
        return async_orm._one(qs.model, result)
    if method in ("first", "last"):
        return result[0] if result else None
    return result


async def _load(qs: QuerySet) -> bool:
    items = await _native_read(qs, "all")
    if items is MISS:
        return _can_adapt(qs) and await async_orm.load(qs)
    qs._result_cache = items
    return True


async def _subscript(qs: QuerySet, key: Any) -> Any:
    """Apply Django's limits to a clone. Only stepped slices and integers evaluate it."""
    if (
        _orm_native._getitem is not _getitem
        or _methods.get("__getitem__") is not _orm_native._slice
        or not _standard_evaluation()
        or not _source(qs)
    ):
        return MISS
    if type(key) is int:
        start, stop, step = key, key + 1, None
    elif type(key) is slice and (key.step is None or type(key.step) is int):
        start, stop, step = key.start, key.stop, key.step
    else:
        return MISS
    if any(value is not None and (type(value) is not int or value < 0) for value in (start, stop)):
        return MISS
    if (cached := qs._result_cache) is not None:
        return cached[key]
    if not standard_iterator(qs._iterable_class):
        return MISS
    if type(qs._query) is Query:
        # A queryset created outside the loop already has a Django Query.
        # Check the clone and limit hooks before asking Django for a lazy slice.
        if (
            not _orm_native._active.unchanged()
            or getattr(qs, "_cloning_enabled", True) is not True
            or not _can_adapt(qs)
        ):
            return MISS
        clone = qs._chain()
        clone.query.set_limits(start, stop)
        load = async_orm.load
    else:
        clone = _orm_native.slice_plan(qs, start, stop)
        if clone is None:
            return MISS
        load = _load
    if type(key) is slice and not step:
        return clone
    if not await load(clone):
        return MISS
    return clone._result_cache[0] if type(key) is int else clone._result_cache[::step]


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
        has_routers()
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
    if not _source(qs) or not _can_adapt(qs) or qs._iterable_class is not ModelIterable:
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
    database = async_orm._query_database(qs)
    if database is None:
        return MISS
    pool = database.pool
    ops = database.wrapper.ops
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


_MANY_PREFIX = "create_forward_many_to_many_manager.<locals>.ManyRelatedManager."
_REVERSE_PREFIX = "create_reverse_many_to_one_manager.<locals>.RelatedManager."
_SIGNATURE_HOOKS = frozenset(("__signature__", "__wrapped__", "__text_signature__"))
_RELATED_CREATE = ("create", "get_or_create", "update_or_create")
_RELATED_WRITES = ("add", "remove", "clear", "set", *_RELATED_CREATE)


def related_write(func):
    """Only Django's generated relation methods use this adapter on a transaction lease."""
    return (
        type(func) is MethodType
        and type(method := func.__func__) is FunctionType
        and method.__globals__ is vars(related_descriptors)
        and method.__name__ in _RELATED_WRITES
        and method.__qualname__.startswith((_MANY_PREFIX, _REVERSE_PREFIX))
    )


def _standard_set_read(*, model_rows=False):
    """Use an async key projection only when Django's synchronous iteration has no hooks."""
    if not _standard_evaluation() or _methods.get("__aiter__") is not async_orm._aiter:
        return False
    # Reverse FK set() reads full models. Many-to-many set() already reads flat keys.
    classes = (
        (django_query.FlatValuesListIterable, django_query.ModelIterable)
        if model_rows
        else (django_query.FlatValuesListIterable,)
    )
    init = original(django_query.BaseIterable, "__init__")
    return all(standard_iterator(cls) and getattr_static(cls, "__init__", None) is init for cls in classes)


def _manager_proxies(manager, *names):
    """Check the manager proxies before calling them on the loop."""
    for name in names:
        proxy = getattr_static(Manager, name, None)
        if (
            type(proxy) is not FunctionType
            or proxy.__code__ is not _proxy
            or getattr(proxy, "__wrapped__", None) is not original(QuerySet, name)
            or getattr_static(manager, name, None) is not proxy
        ):
            return False
    return True


def _relation_arguments(manager, method, args, kwargs):
    """Leave argument errors and application signature hooks to Django."""
    if not _SIGNATURE_HOOKS.isdisjoint(vars(method)) or (kwargs and any(type(key) is not str for key in kwargs)):
        return None
    try:
        return signature(method, follow_wrapped=False).bind(manager, *args, **kwargs).arguments
    except TypeError:
        return None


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
    if type(func) is MethodType and type(func.__func__) is FunctionType:
        if (evaluate := _evaluation.get(func.__func__)) is not None:
            args, func = (func.__self__, *args), evaluate
    elif type(func) is FunctionType:
        func = _evaluation.get(func, func)
    if func is getitem:
        return await _subscript(*args) if len(args) == 2 and not kwargs else MISS
    if func is list or func is tuple or func is len or func is bool or func is iter or func is _fetch:
        if len(args) != 1 or kwargs or not _standard_evaluation() or not _source(args[0], related=True):
            return MISS
        qs = args[0]
        cached = qs._result_cache
        if cached is not None:
            # Django uses these rows directly. A method such as get() can still clone the query.
            if qs._prefetch_related_lookups and qs._prefetch_done is not True:
                return MISS
        else:
            # Bolt also calls _fetch_all on a thread when Django's compiler
            # declines a query. Never intercept that fallback recursively.
            if func is _fetch and not _orm_native.is_plan(qs):
                return MISS
            if not await _load(qs):
                return MISS
            cached = qs._result_cache
        return None if func is _fetch else func(cached)

    if type(func) is MethodType and type(func.__func__) is FunctionType:
        adapter = _adapters.get(func.__func__)
        receiver = func.__self__
        if adapter is None and writes and related_write(func):
            from . import _orm_many, _orm_related_create, _orm_reverse, _orm_transaction  # noqa: PLC0415

            method = func.__func__
            if method.__name__ in _RELATED_CREATE:
                if not args and (result := await _orm_related_create.create(receiver, method, kwargs)) is not MISS:
                    return result
            else:
                writer = _orm_reverse if method.__qualname__.startswith(_REVERSE_PREFIX) else _orm_many
                if await writer.write(receiver, method, args, kwargs):
                    return None
            _orm_transaction.allow_fallback()
            return MISS
        if (
            adapter is None
            and not args
            and not kwargs
            and (method := func.__func__).__globals__ is vars(related_descriptors)
            and method.__name__ in ("count", "exists")
            and (sync := _methods.get(method.__name__)) is original(QuerySet, method.__name__)
            and (adapter := _adapters.get(sync)) is not None
        ):
            receiver = _many_terminal(receiver, method)
            if receiver is None:
                return MISS
            # A prefetched relation can still have a deferred filter.
            # Neither count nor exists should apply it to cached rows.
            if type(cached := receiver._result_cache) is list:
                return len(cached) if method.__name__ == "count" else bool(cached)
    elif type(func) is FunctionType and args and (adapter := _adapters.get(func)) is not None:
        receiver, args = args[0], args[1:]
    else:
        return MISS
    if adapter is None or (adapter.write and not writes):
        return MISS
    name = adapter.sync.__name__

    # These stock reads take no arguments or get(**filters). Keep Django's
    # argument errors for every other call, including a second self argument.
    simple = (
        adapter.sync in _reads
        and not args
        and (not kwargs or name == "get" and all(type(k) is str and k != "self" for k in kwargs))
    )
    if simple:
        values = {"kwargs": kwargs} if kwargs else {}
    else:
        try:
            values = adapter.params.bind(receiver, *args, **kwargs).arguments
        except TypeError:
            return MISS
        del values["self"]
    related = simple or name in ("get", "contains", "in_bulk", "aggregate", "earliest", "latest")
    if adapter.owner is Manager:
        if not (standard_manager(receiver) and type(receiver).get_queryset is _get_queryset) and not (
            related and _related_manager(receiver)
        ):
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
    else:
        if _methods.get(name) is not adapter.sync or not _source(receiver, related=related):
            return MISS
        if name in ("get", "first", "last", "earliest", "latest") and not _standard_evaluation():
            return MISS
        if name in ("first", "last"):
            # Django slices even a queryset that already has a resolved Query.
            expected = _orm_native._slice if _orm_native.enabled else _getitem
            if not _standard_ordering() or _methods.get("__getitem__") is not expected:
                return MISS
        if simple:
            # Django never compiles count() or exists() on a cached queryset.
            if name in ("count", "exists") and type(cached := receiver._result_cache) is list:
                return len(cached) if name == "count" else bool(cached)
            # Native lookups accept only exact, supported inputs. On a miss
            # inspect the full call before running any of Django's builders.
            result = await _native_read(receiver, name, kwargs)
            if result is not MISS:
                return result
        if not _can_adapt(receiver, rows=name not in ("aggregate", "count", "exists", "explain")):
            return MISS

    if name in ("get", "get_or_create", "update_or_create"):
        if not safe_filters(receiver.model, values.pop("args", ()), values.pop("kwargs", {})):
            return MISS
    elif name in ("bulk_create", "bulk_update"):
        objects = values.pop("objs")
        if type(objects) not in (tuple, list) or not all(_plain_row(obj, receiver.model) for obj in objects):
            return MISS
    elif name == "contains":
        if not _plain_row(values.pop("obj"), receiver.model) or not _key_lookup(receiver.model, "pk", "exact"):
            return MISS
    elif (
        name == "in_bulk"
        and values.get("id_list") is not None
        and not _key_lookup(receiver.model, values.get("field_name", "pk"), "in")
    ):
        return MISS
    if values and not safe_value(values):
        return MISS
    return await adapter.asynchronous(receiver, *args, **kwargs)
