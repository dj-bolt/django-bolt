"""Writes through Django's generated reverse foreign-key manager."""

from __future__ import annotations

from inspect import getattr_static

from asgiref.sync import sync_to_async
from django.db import NotSupportedError
from django.db.models import ForeignKey, ForeignObject, Model, QuerySet
from django.db.models.fields.related_descriptors import ForwardManyToOneDescriptor
from django.db.models.options import Options

from . import (
    _core,
    _orm_direct,
    _orm_native_writes,
    _orm_relations,
    _orm_rows,
    _orm_save,
    _orm_schema,
    _orm_transaction,
    _orm_writes,
)
from ._orm_hooks import constants, django_hooks, original, stock

_METHODS = ("add", "set", "_check_fk_val", "_remove_prefetched_objects")
_NULLABLE = ("remove", "clear", "_clear")
_FIELD = (
    "get_cached_value",
    "get_foreign_related_value",
    "get_local_related_value",
    "is_cached",
    "set_cached_value",
    "delete_cached_value",
)
_values = vars(ForeignObject).get("get_instance_value_for_fields")
_CHECKS = _core._OrmGuard(
    (
        *django_hooks((QuerySet,), ("all", "values_list", "update")).values(),
        *django_hooks((ForeignKey,), _FIELD).values(),
        *django_hooks((Options,), ("get_ancestor_link",)).values(),
        *django_hooks((Model,), ("_prepare_related_fields_for_save", "_is_pk_set", "get_deferred_fields")).values(),
        constants(QuerySet, aupdate=_orm_writes.aupdate),
        constants(ForeignKey, ("get_instance_value_for_fields",)),
        constants(
            ForeignObject,
            get_instance_value_for_fields=_values
            if type(_values) is staticmethod and stock("get_instance_value_for_fields", _values.__func__)
            else None,
        ),
        constants(vars(Model), __eq__=original(Model, "__eq__"), __hash__=original(Model, "__hash__")),
    )
).unchanged


def _ordinary_saves(manager, objects):
    """Check save hooks and all fields before entering a private transaction."""
    model = manager.model
    if (
        not _orm_direct._standard_set_read(model_rows=True)
        or not _orm_rows._related_guard.unchanged()
        or "set_cached_value" in vars(manager.field.remote_field)
        or type(vars(manager.instance._state).get("fields_cache", {})) is not dict
        or any(getattr_static(model, name, None) is not hook for name, hook in _orm_save._SAVE_HOOKS.items())
        or not _orm_save._ordinary(model)
    ):
        return False
    qs = QuerySet(model=model)
    if not objects:
        return _orm_writes._insert_fields(qs, [], keep_pk=True) is not None
    return all(
        vars(obj._state).get("fields_cache", {}).keys() <= {manager.field.name}
        and _orm_save._save_plan(obj, qs, False, False, None) is not None
        for obj in objects
    )


def _ready(manager, method, objects, bulk):
    """Validate the entire batch before the first assignment, including the live field descriptors."""
    if (
        not _orm_direct._related_manager(manager)
        or type(field := vars(manager).get("field")) is not ForeignKey
        or method is not original(type(manager), method.__name__)
        or not _CHECKS()
        or type(pk := vars(Model).get("pk")) is not property
        or pk.fget is not original(Model, "_get_pk_val")
        or not _orm_native_writes.standard_update()
        or not _orm_direct._through_manager(model := manager.model)
        or not _orm_direct._plain_model(model)
        or "__eq__" in vars(model)
        or "__hash__" in vars(model)
        or type(field.null) is not bool
        or any(name in vars(field) for name in _FIELD)
        or type(descriptor := vars(model).get(field.name)) is not ForwardManyToOneDescriptor
        or vars(descriptor).get("field") is not field
        or not (schema := _orm_schema.schema_for(model))
        or not schema.resolves_fields()
        or (key := _orm_relations._column(schema, schema._pk)) is None
        or (link := _orm_relations._column(schema, field)) is None
        or not schema.accepts(((key, "in"), (link, "exact")))
        or not _orm_rows._plain(model, schema.names)
        or not _orm_rows._same_cache(field, field.name)
    ):
        return None
    if method.__name__ == "set" and field.null and not _orm_direct._standard_set_read(model_rows=True):
        return None
    for name in _METHODS + (_NULLABLE if field.null else ()):
        if getattr_static(manager, name, None) is not original(type(manager), name):
            return None
    if not _orm_direct._manager_proxies(manager, "using", "filter"):
        return None
    alias = manager.instance._state.db
    if any(not _orm_direct._plain_row(obj, model) for obj in objects):
        return None
    if _orm_relations._loaded_keys(objects, model._meta.pk, model) is None:
        return None
    parent = field.get_foreign_related_value(manager.instance) if method.__name__ == "remove" else None
    for obj in objects:
        state = vars(obj._state)
        if (
            state.get("adding") is not False
            or type(db := state.get("db")) is not str
            or db != alias
            or type(cache := state.get("fields_cache", {})) is not dict
            or any(type(key) is not str for key in cache)
            or (parent is not None and field.get_local_related_value(obj) != parent)
        ):
            return None
    return alias if bulk or _ordinary_saves(manager, objects) else None


async def _save(manager, method, row, alias, *, unlink):
    # A hook can appear while fetching rows or awaiting the previous save.
    # The lease must roll back instead of replaying writes on another connection.
    if _ready(manager, method, (row,), False) != alias:
        raise NotSupportedError("The reverse foreign-key save requires a synchronous hook.")
    field = manager.field.name
    setattr(row, field, None if unlink else manager.instance)
    await _orm_save.asave(row, using=alias, update_fields=[field] if unlink else None)


async def _run(manager, method, objects, clear, bulk, alias):
    name = method.__name__
    old = ()
    if name == "remove":
        old = {obj.pk for obj in objects}
    elif name == "clear" or name == "set" and manager.field.null and clear:
        old = None
    elif name == "set" and manager.field.null:
        # Stock Model equality/hash only compare concrete model and pk.
        # Avoid constructing objects solely to compute the difference.
        old = {pk async for pk in manager.using(alias).values_list("pk", flat=True)}
        if _ready(manager, method, objects, bulk) != alias:
            return False
        additional = []
        for obj in objects:
            if obj.pk in old:
                old.remove(obj.pk)
            else:
                additional.append(obj)
        objects = additional
    if old is None or old:
        rows = manager if old is None else manager.filter(pk__in=old)
        rows = rows.using(alias)
        if bulk:
            await rows.aupdate(**{manager.field.name: None})
        else:
            # remove()/clear() save newly fetched rows, never the supplied objects.
            async for row in rows:
                await _save(manager, method, row, alias, unlink=True)
        if name == "set" and _ready(manager, method, objects, bulk) != alias:
            raise NotSupportedError("The reverse foreign-key assignment requires a synchronous hook.")
    if name in ("add", "set") and objects:
        if bulk:
            for obj in objects:
                setattr(obj, manager.field.name, manager.instance)
            rows = manager.model._base_manager.using(alias).filter(pk__in=[obj.pk for obj in objects])
            await rows.aupdate(**{manager.field.name: manager.instance})
        else:
            for obj in objects:
                await _save(manager, method, obj, alias, unlink=False)
    return True


async def write(manager, method, args, kwargs):
    """Leave validation errors, custom saves and application iterators entirely to Django."""
    tx = _orm_transaction.active_atomic()
    if tx is None and _orm_transaction._active.get() is not None:
        return False
    if (params := _orm_direct._relation_arguments(manager, method, args, kwargs)) is None:
        return False
    objects = params.get("objs", ())
    clear = params.get("clear", False)
    bulk = params.get("bulk", True)
    if (
        type(objects) not in (tuple, list)
        or type(clear) is not bool
        or type(bulk) is not bool
        or (not bulk and tx is not None)
        or (alias := _ready(manager, method, objects, bulk)) is None
    ):
        return False
    if tx is not None:
        _orm_transaction._same_database(tx, alias)
    if method.__name__ == "remove" and not objects:
        return True
    if bulk and (method.__name__ != "set" or not manager.field.null):
        return await _run(manager, method, objects, clear, bulk, alias)

    # Django snapshots set() before the first read or write. Per-row saves
    # also share a single transaction, even on a non-nullable relation.
    snapshot = tuple(objects)
    entered = False
    try:
        async with _orm_transaction.atomic(alias):
            entered = True
            if _ready(manager, method, snapshot, bulk) == alias and await _run(
                manager, method, snapshot, clear, bulk, alias
            ):
                return True
    except NotSupportedError:
        if entered:
            raise
    if snapshot is objects:
        return False
    await _orm_transaction.fallback(sync_to_async(method.__get__(manager)), snapshot, clear=clear, bulk=bulk)
    return True
