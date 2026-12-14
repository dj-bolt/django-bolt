"""Opt-in PostgreSQL ORM writes on the worker loop."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.exceptions import EmptyResultSet, ImproperlyConfigured, SynchronousOnlyOperation
from django.db import connections
from django.db.models import AutoField, BigAutoField, ForeignKey, Model, OneToOneField, QuerySet, SmallAutoField
from django.db.models.sql import Query, UpdateQuery

from . import (
    _orm_bulk_update,
    _orm_delete,
    _orm_native,
    _orm_native_writes,
    _orm_save,
    _orm_transaction,
    _orm_upsert,
    async_orm,
)
from ._orm_bulk_create import abulk_create as abulk_create
from ._orm_queryset import standard_queryset

SETTING = "BOLT_ASYNC_ORM_WRITES_ON_LOOP"
_update = QuerySet.update
_aupdate = QuerySet.aupdate
_bulk_create = QuerySet.bulk_create
_abulk_create = QuerySet.abulk_create


def configure(reads: bool, *, supported: bool) -> None:
    enabled = getattr(settings, SETTING, False)
    if type(enabled) is not bool:
        raise ImproperlyConfigured(f"{SETTING} must be a bool, got {type(enabled).__name__} {enabled!r}.")
    if enabled and not reads:
        raise ImproperlyConfigured(f"{SETTING} requires {async_orm.SETTING}.")
    _orm_delete.configure(enabled and supported)
    _orm_upsert.configure(enabled and supported)
    _orm_save.configure(enabled and supported)
    _orm_bulk_update.configure(enabled and supported)
    for name, method, original in (
        ("aupdate", aupdate, _aupdate),
        ("abulk_create", abulk_create, _abulk_create),
    ):
        if enabled and supported:
            if QuerySet.__dict__[name] is original:
                setattr(QuerySet, name, method)
        elif QuerySet.__dict__[name] is method:
            setattr(QuerySet, name, original)


async def _writer(queryset: QuerySet) -> Any:
    # Set before routing, just as QuerySet.update() and bulk_create() do.
    queryset._for_write = True
    pool = async_orm._pool_of_queryset(queryset)
    if pool is None:
        return None
    wrapper = connections[pool.alias]
    if wrapper.connection is not None and not wrapper.autocommit:
        return None
    if not await async_orm._prepare(pool, wrapper):
        return None
    return pool


def _update_sql(queryset: QuerySet, alias: str, kwargs: dict[str, Any]) -> tuple[str, Any] | None:
    """Compile one UPDATE. None means it would take multiple statements."""
    try:
        statement = _orm_native_writes.compile_update(queryset, connections[alias], kwargs)
        if statement is not None:
            return statement
        # A pending plan has no Django Query to clone. Replay it directly
        # into a private UpdateQuery and let Django resolve all assignments.
        state = _orm_native.pending(queryset)
        query = state.resolve(UpdateQuery) if state is not None else queryset.query.chain(UpdateQuery)
        query.add_update_values(kwargs)
        if query.related_updates:
            return None
        query.clear_select_clause()
        return query.get_compiler(using=alias).as_sql()
    except EmptyResultSet:
        return "", ()


def _can_update(queryset: QuerySet) -> bool:
    """Check the guards shared by autocommit and explicit transactional updates."""
    if not standard_queryset(queryset) or QuerySet.update is not _update or queryset.model._meta.parents:
        return False
    if (state := _orm_native.pending(queryset)) is not None and not state.plan.has_annotations:
        return not state.plan.is_sliced
    query = queryset.query
    return (
        type(query) is Query
        and not query.combinator
        and not query.is_sliced
        and not query.distinct_fields
        and not (query.annotations and query.order_by)
    )


async def aupdate(self: QuerySet, **kwargs: Any) -> int:
    """Django resolves expressions and joins. Multi-table updates stay on a thread."""
    if not _can_update(self):
        return await _orm_transaction.fallback(_aupdate, self, **kwargs)
    pool = await _writer(self)
    if pool is None:
        return await _orm_transaction.fallback(_aupdate, self, **kwargs)
    try:
        statement = _update_sql(self, pool.alias, kwargs)
    except SynchronousOnlyOperation:
        statement = None
    if statement is None:
        return await _orm_transaction.fallback(_aupdate, self, **kwargs)
    sql, params = statement
    # Outside the fallback block: a cancelled or failed write must never be replayed.
    count = await pool.command(connections[pool.alias], sql, params) if sql else 0
    if count is None:
        # Acquisition refused the slot before the command was sent.
        return await _orm_transaction.fallback(_aupdate, self, **kwargs)
    self._result_cache = None
    return count


aupdate.alters_data = True


def _insert_fields(queryset: QuerySet, objs: list, *, keep_pk: bool = False) -> list | None:
    """Bulk creates partition by primary key after Django prepares the objects."""
    opts = queryset.model._meta
    if (
        opts.parents
        or opts.order_with_respect_to
        or queryset.model._prepare_related_fields_for_save is not Model._prepare_related_fields_for_save
        or queryset.model._is_pk_set is not Model._is_pk_set
        or queryset.model.get_deferred_fields is not Model.get_deferred_fields
        or queryset.model.__setattr__ is not Model.__setattr__
        or type(opts.pk) not in (AutoField, BigAutoField, SmallAutoField)
        or opts.pk.has_default()
        or list(opts.db_returning_fields) != [opts.pk]
    ):
        return None
    fields = opts.concrete_fields
    if any(
        field.generated
        or "pre_save" in vars(field)
        or field.has_db_default()
        or (type(field).__module__ != "django.db.models.fields" and type(field) not in (ForeignKey, OneToOneField))
        for field in fields
    ):
        return None
    if any(
        type(obj) is not queryset.model or obj.get_deferred_fields() or (obj.pk is not None and type(obj.pk) is not int)
        for obj in objs
    ):
        return None
    if keep_pk or objs[0]._is_pk_set():
        return list(fields)
    return [field for field in fields if field is not opts.pk]
