"""The signal-free path for Django's generated many-to-many managers."""

from __future__ import annotations

from functools import lru_cache
from inspect import getattr_static, signature
from types import FunctionType

from asgiref.sync import sync_to_async
from django import VERSION
from django.db import NotSupportedError
from django.db.models import AutoField, BigAutoField, Field, ForeignKey, Manager, QuerySet, SmallAutoField, signals
from django.db.models.base import ModelState
from django.db.models.fields import NOT_PROVIDED, related_descriptors, return_None
from django.utils.functional import cached_property

from . import _core, _orm_cascade, _orm_delete, _orm_direct, _orm_relations, _orm_transaction, _orm_writes
from ._orm_hooks import check_cached, constants, django_hooks, original, standard_q
from ._orm_queryset import standard_manager

_MANAGER_METHODS = (
    "add",
    "remove",
    "clear",
    "set",
    "_remove_prefetched_objects",
    "_get_target_ids",
    "_get_add_plan",
    "_add_items",
    "_remove_items",
    "_build_remove_filters",
)
if VERSION >= (6, 1):
    _MANAGER_METHODS += ("_add_base", "_remove_base", "_clear_base", "set_base")
_METHOD_KEYS = frozenset(_MANAGER_METHODS)
_SIGNATURE = frozenset(("__signature__", "__wrapped__", "__text_signature__"))


@lru_cache
def _manager_methods(cls):
    """Cache identities only. Check the generated class and its instance on every call."""
    methods = {name: original(cls, name) for name in _MANAGER_METHODS}
    return _core._OrmGuard((constants(cls, ("symmetrical", "reverse"), **methods),))


_KEYS = (AutoField, BigAutoField, SmallAutoField)
_KEY_HOOKS = ("get_default", "has_default", "has_db_default", "get_pk_value_on_save")
_CHECKS = _core._OrmGuard(
    (
        *django_hooks(
            (QuerySet,),
            (
                "values_list",
                "_has_filters",
                "bulk_create",
                "_check_bulk_create_options",
                "_prepare_for_bulk_create",
                "_batched_insert",
                "_insert",
                "delete",
            ),
        ).values(),
        *django_hooks(_KEYS, _KEY_HOOKS).values(),
        *django_hooks((ForeignKey,), ("get_foreign_related_value", "get_prep_value")).values(),
        constants(vars(related_descriptors), signals=signals),
    )
).unchanged


def _ordinary_key(key):
    """Constructing the link and preparing bulk_create() can both request its key."""
    data = vars(key)
    if (
        type(key) not in _KEYS
        or any(name in data for name in _KEY_HOOKS)
        or data.get("default") is not NOT_PROVIDED
        or data.get("db_default") is not NOT_PROVIDED
    ):
        return False
    # A warm field caches its factory. Leave a cold cached_property unevaluated.
    factory = getattr_static(key, "_get_default", None)
    return factory is return_None or factory is original(Field, "_get_default", cached_property)


def _ready(manager, method, objects):
    """Check before opening a lease and again after any await that can change application hooks."""
    if (
        not _orm_direct._related_manager(manager, many=True)
        or method is not original(type(manager), method.__name__)
        or not _METHOD_KEYS.isdisjoint(vars(manager))
        or not check_cached(_manager_methods, type(manager))
        or not _CHECKS()
        or not standard_q()
        or not _orm_cascade.standard_delete()
        or (columns := _orm_direct._through_columns(manager)) is None
    ):
        return None
    alias = manager.instance._state.db
    through = manager.through
    data = vars(manager)
    schema, source, target = columns
    if (
        type(data.get("symmetrical")) is not bool
        or type(data.get("reverse")) is not bool
        or through._meta.auto_created is not (manager.model if manager.reverse else type(manager.instance))
        or manager.target_field.remote_field.model is not manager.model
        or any(
            "get_foreign_related_value" in vars(link) or "get_prep_value" in vars(link)
            for link in (manager.source_field, manager.target_field)
        )
        or type(through._default_manager) is not Manager
        or not standard_manager(through._default_manager)
        or through._default_manager._queryset_class is not QuerySet
        or through._default_manager.model is not through
        or not _ordinary_key(through._meta.pk)
        or not _orm_direct._can_build(through)
        or not _orm_direct._plain_model(manager.model)
        or not schema.can_filter(((source, "exact"), (target, "in")))
        or (manager.symmetrical and not schema.can_filter(((target, "exact"), (source, "in"))))
        or signals.pre_delete.has_listeners(through)
        or signals.post_delete.has_listeners(through)
        or not {"send", "has_listeners"}.isdisjoint(vars(signals.m2m_changed))
        or not manager._get_add_plan(alias, manager.source_field_name)[2]
        or QuerySet.adelete is not _orm_delete.adelete
        or QuerySet.abulk_create is not _orm_writes.abulk_create
    ):
        return None
    for name in ("using", "values_list"):
        proxy = getattr_static(Manager, name, None)
        if (
            type(proxy) is not FunctionType
            or proxy.__code__ is not _orm_direct._proxy
            or getattr(proxy, "__wrapped__", None) is not original(QuerySet, name)
            or getattr_static(manager, name, None) is not proxy
        ):
            return None
    if not all(
        type(obj) is int
        or (
            type(obj) is manager.model
            and type(state := vars(obj).get("_state")) is ModelState
            and type(db := vars(state).get("db")) is str
            and db == alias
            and _orm_relations.loaded_assignment(manager.target_field, obj) is not None
        )
        for obj in objects
    ):
        return None
    return alias


async def _run(manager, method, objects, clear, alias):
    name = method.__name__
    links = manager.through._default_manager.using(alias)
    # Django 6.1 invalidates a prefetched set before loading its old ids.
    # Older versions load those ids first, then invalidate via remove/add.
    if name != "set" or VERSION >= (6, 1) or clear:
        manager._remove_prefetched_objects()
    if name == "set" and not clear:
        target = manager.target_field.target_field.attname
        old = {key async for key in manager.using(alias).values_list(target, flat=True)}
        if _ready(manager, method, objects) != alias:
            return False
        additional = []
        for obj in objects:
            key = (
                manager.target_field.get_foreign_related_value(obj)[0]
                if type(obj) is manager.model
                else manager.target_field.get_prep_value(obj)
            )
            if key in old:
                old.remove(key)
            else:
                additional.append(obj)
        objects = additional
        if VERSION < (6, 1):
            manager._remove_prefetched_objects()
    elif name == "remove":
        old = {
            manager.target_field.get_foreign_related_value(obj)[0] if type(obj) is manager.model else obj
            for obj in objects
        }
    else:
        old = None
    if clear or old:
        values = Manager.get_queryset(manager).using(alias) if clear else old
        await links.filter(manager._build_remove_filters(values)).adelete()
        # Django always sends post_remove/post_clear, even if no link matched.
        # A receiver connected while deleting cannot run on this lease.
        if signals.m2m_changed.receivers and signals.m2m_changed.has_listeners(manager.through):
            raise NotSupportedError("A many-to-many receiver connected during deletion.")
    if name in ("add", "set") and objects:
        directions = [(manager.source_field_name, manager.target_field_name)]
        if manager.symmetrical:
            directions.append((manager.target_field_name, manager.source_field_name))
        for index, (source, target) in enumerate(directions):
            if (clear or old or index) and _ready(manager, method, objects) != alias:
                raise NotSupportedError("The many-to-many insert requires a synchronous hook.")
            ids = manager._get_target_ids(target, objects)
            rows = [manager.through(**{f"{source}_id": manager.related_val[0], f"{target}_id": key}) for key in ids]
            await links.abulk_create(rows, ignore_conflicts=True)
    return True


async def write(manager, method, args, kwargs):
    """Decline before a write. A lease error or uncertain COMMIT must never cause a replay."""
    if _orm_transaction.active_atomic() is None and _orm_transaction._active.get() is not None:
        return False
    if not _SIGNATURE.isdisjoint(vars(method)):
        return False
    try:
        params = signature(method, follow_wrapped=False).bind(manager, *args, **kwargs).arguments
    except TypeError:
        return False
    objects = params.get("objs", ())
    clear = params.get("clear", method.__name__ == "clear")
    if (
        type(objects) not in (tuple, list)
        or type(clear) is not bool
        or params.get("through_defaults") is not None
        or (alias := _ready(manager, method, objects)) is None
    ):
        return False
    snapshot = tuple(objects)
    entered = False
    try:
        async with _orm_transaction.atomic(alias):
            entered = True
            if _ready(manager, method, snapshot) == alias and await _run(manager, method, snapshot, clear, alias):
                return True
    except NotSupportedError:
        if entered:
            raise
    if method.__name__ == "set" and snapshot is not objects:
        # Django snapshots set() inputs before opening the transaction. A
        # connection receiver can modify the list and install a new listener.
        await _orm_transaction.fallback(sync_to_async(method.__get__(manager)), snapshot, clear=clear)
        return True
    return False
