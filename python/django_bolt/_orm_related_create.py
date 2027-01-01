"""Dispatch Django's generated relation helpers through the scoped QuerySet."""

from __future__ import annotations

import copyreg
from inspect import getattr_static
from types import FunctionType

from asgiref.sync import sync_to_async
from django.db.models import Manager, QuerySet

from . import _orm_direct, _orm_many, _orm_save, _orm_transaction
from ._orm_eligibility import safe_filters, safe_value
from ._orm_hooks import original

_COPY = frozenset((*_orm_direct._copy_hooks, "db_manager", "__new__", "__setattr__"))


def _adapter(manager, method):
    """Check the generated method, db_manager() copy and inherited Manager proxy."""
    name = method.__name__
    cls = type(manager)
    if (
        method is not original(cls, name)
        or getattr_static(manager, name, None) is not method
        or not _orm_direct._through_manager(manager.model)
        or cls in copyreg.dispatch_table
        or not _COPY.isdisjoint(vars(cls))
        or not _COPY.isdisjoint(vars(manager))
        or type(proxy := getattr_static(Manager, name, None)) is not FunctionType
        or (adapter := _orm_direct._adapters.get(proxy)) is None
        or adapter.owner is not Manager
        or adapter.sync is not original(QuerySet, name)
        or adapter.asynchronous is not _orm_direct._methods.get(f"a{name}")
    ):
        return None
    return adapter.asynchronous


async def create(manager, method, kwargs):
    tx = _orm_transaction.active_atomic()
    if (tx is None and _orm_transaction._active.get() is not None) or any(
        type(k) is not str or k == "self" for k in kwargs
    ):
        return _orm_direct.MISS
    name = method.__name__
    many = method.__qualname__.startswith(_orm_direct._MANY_PREFIX)
    if many:
        if _orm_many._ready(manager, method, ()) is None or manager.get_prefetch_cache() is not None:
            return _orm_direct.MISS
        add = getattr_static(manager, "add")
        kwargs = kwargs.copy()
        through_defaults = kwargs.pop("through_defaults", None)
        if through_defaults is not None and (tx is not None or name == "create" or not safe_value(through_defaults)):
            return _orm_direct.MISS
    elif not _orm_direct._related_manager(manager) or any(
        getattr_static(manager, key, None) is not original(type(manager), key)
        for key in ("_check_fk_val", "_remove_prefetched_objects")
    ):
        return _orm_direct.MISS

    if (execute := _adapter(manager, method)) is None or not safe_value(kwargs):
        return _orm_direct.MISS
    if name != "create":
        filters = {k: v for k, v in kwargs.items() if k not in ("defaults", "create_defaults")}
        if not safe_filters(manager.model, (), filters):
            return _orm_direct.MISS
    if not many:
        # _related_manager() requires a loaded parent key and no prefetch cache.
        manager._check_fk_val()
        if name == "create":
            manager._remove_prefetched_objects()
        kwargs = {**kwargs, manager.field.name: manager.instance}

    # No runtime routers are present. Django's super() proxy still invokes
    # get_queryset() on the bound manager, including the relation predicate.
    alias = manager.instance._state.db
    if tx is not None:
        _orm_transaction._same_database(tx, alias)
    qs = manager.db_manager(alias).get_queryset()
    if not _orm_direct._source(qs, related=True) or not _orm_direct._can_adapt(qs) or not _orm_save._ordinary(qs.model):
        return _orm_direct.MISS
    result = await execute(qs, **kwargs)
    if many and (name == "create" or result[1]):
        # Django calls add() separately after writing the target. Recheck
        # listeners and the add method. Only add() may fall back now.
        obj = result if name == "create" else result[0]
        if not await _orm_many.write(manager, add, (obj,), {"through_defaults": through_defaults}):
            await _orm_transaction.fallback(sync_to_async(lambda: manager.add(obj, through_defaults=through_defaults)))
    return result
