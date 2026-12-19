"""Opt-in PostgreSQL ORM writes on the worker loop."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.exceptions import EmptyResultSet, ImproperlyConfigured, SynchronousOnlyOperation
from django.db import NotSupportedError
from django.db.models import AutoField, BigAutoField, F, ForeignKey, Model, OneToOneField, QuerySet, SmallAutoField
from django.db.models.sql import Query, UpdateQuery

from . import (
    _orm_bulk_update,
    _orm_delete,
    _orm_native,
    _orm_native_writes,
    _orm_postgres,
    _orm_resolved,
    _orm_save,
    _orm_transaction,
    _orm_upsert,
    async_orm,
)
from ._orm_bulk_create import abulk_create as abulk_create
from ._orm_eligibility import _insert_operands, safe_value
from ._orm_queryset import standard_queryset
from ._orm_relations import loaded_assignment

SETTING = "BOLT_ASYNC_ORM_WRITES_ON_LOOP"
_update = QuerySet.update
_aupdate = QuerySet.aupdate
_bulk_create = QuerySet.bulk_create
_abulk_create = QuerySet.abulk_create
_MISSING = object()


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


async def _writer(queryset: QuerySet, *, update: bool = False) -> async_orm._Database | None:
    # Set before routing, just as QuerySet.update() and bulk_create() do.
    queryset._for_write = True
    db = async_orm._query_database(queryset)
    if db is None:
        return None
    if db.pool.pg_version is None:
        await db.pool.prepare()
    if not async_orm._prepare_wrapper(db.pool, db.wrapper):
        return None
    # A local UPDATE validates backend and field hooks in its native compiler.
    # Recheck the full backend before resolving a declined assignment in Django.
    if not update and not _safe_backend(db.wrapper):
        return None
    return db


def _safe_backend(wrapper):
    # Class overrides also apply on the Django worker. Instance overrides
    # belong to this wrapper and must reach its original Django compiler.
    backend = _orm_postgres._backend(type(wrapper))
    if backend is None:
        return False
    guard, operations, _, _, _ = backend
    return (
        type(wrapper.ops) is operations
        and guard.unchanged()
        and _orm_native_writes._operations(operations).unchanged()
        and _orm_native_writes._RESOLVED_FIELD_HOOKS.unchanged()
    )


def _owns_adapters(wrapper):
    overrides = vars(wrapper.ops)
    return not (_orm_native_writes._OPS.isdisjoint(overrides) and _orm_postgres._OPS_OVERRIDES.isdisjoint(overrides))


def _check_prepared_retry(wrapper):
    # A worker would compile the write again on a different wrapper. Its
    # adapters need not produce the same parameters as the original ones.
    if _owns_adapters(wrapper):
        raise NotSupportedError(
            "A write prepared by connection-local adapters cannot be retried on another connection."
        )


def _safe_rows(rows, fields, *, insert=False):
    """Inspect stored inputs before pre_save(), CASE or a field adapter can run user code."""
    names = tuple(field.attname for field in fields)
    leased = _orm_transaction.active_atomic() is not None
    for obj in rows:
        data = vars(obj)
        for name in names:
            value = data.get(name, _MISSING)
            if not safe_value(value, sql_only=True, leased=leased):
                # Only an expression position can contain a scalar QuerySet.
                # The INSERT compiler checks these identities again per batch.
                operands = _insert_operands(value, leased=leased) if insert else None
                if not operands or not safe_value(value, sql_only=True, leased=leased, _order_refs=operands):
                    return False
            # Direct column references are not valid in INSERT. Leave a
            # malformed batch to Django before starting a new transaction,
            # as a preceding batch can still raise a database error first.
            if insert and type(value) is F and len(rows) > 1 and not leased:
                return False
    return True


def _safe_assignments(queryset, values, *, in_transaction=False):
    fields = queryset.model._meta._forward_fields_map
    for name, value in values.items():
        field = fields.get(name)
        if field is None or not safe_value(field, sql_only=True):
            return False
        if not safe_value(value, sql_only=True, leased=in_transaction) and loaded_assignment(field, value) is None:
            return False
    return True


def _update_sql(
    queryset: QuerySet, wrapper: Any, kwargs: dict[str, Any], *, bulk: bool = False, in_transaction: bool = False
) -> tuple[str, Any] | None:
    """Compile one UPDATE. None means it would take multiple statements."""
    try:
        statement = _orm_native_writes.compile_update(queryset, wrapper, kwargs)
        if statement is not None:
            return statement
        # add_update_values() can invoke resolve_expression() before the
        # compiler exists. Recheck after inspecting operands, which can resolve
        # more fields. Bulk CASEs were checked before constructing them.
        if not bulk and (
            not _safe_backend(wrapper)
            or not _safe_assignments(queryset, kwargs, in_transaction=in_transaction)
            or not _safe_backend(wrapper)
        ):
            return None
        # A pending plan has no Django Query to clone. Replay it directly
        # into a private UpdateQuery and let Django resolve all assignments.
        state = _orm_native.pending(queryset)
        query = state.resolve(UpdateQuery) if state is not None else queryset.query.chain(UpdateQuery)
        query.add_update_values(kwargs)
        if query.related_updates:
            return None
        query.clear_select_clause()
        compiler = query.get_compiler(using=wrapper.alias)
        if "pk" in query.annotations or "pk__in" in query.annotations:
            # A joined UPDATE can introduce a lookup on the alias. Leave
            # a replacement lookup on the owning worker if validation fails.
            return _orm_resolved.compile_statement(compiler, in_transaction=in_transaction)
        return _orm_resolved.render(compiler, in_transaction=in_transaction)
    except EmptyResultSet:
        return "", ()


def _can_update(queryset: QuerySet) -> bool:
    """Check the guards shared by autocommit and explicit transactional updates."""
    if not standard_queryset(queryset) or QuerySet.update is not _update or queryset.model._meta.parents:
        return False
    if (state := _orm_native.pending(queryset)) is not None and not state.plan.has_annotations:
        return state.combinator is None and not state.plan.is_sliced and not state.plan.distinct_fields
    query = queryset.query
    return (
        type(query) is Query
        and not query.combinator
        and not query.is_sliced
        and not query.distinct_fields
        and not (query.annotations and query.order_by)
    )


async def _worker_update(queryset, values):
    # Resolving a pending plan for one worker-only assignment must not
    # materialize a reused queryset. Keep Django's cache invalidation.
    if _orm_native.pending(queryset) is None:
        return await _orm_transaction.fallback(_aupdate, queryset, **values)
    count = await _orm_transaction.fallback(_aupdate, queryset._chain(), **values)
    queryset._result_cache = None
    return count


async def aupdate(self: QuerySet, **kwargs: Any) -> int:
    """Django resolves expressions and joins. Multi-table updates stay on a thread."""
    if not _can_update(self):
        return await _orm_transaction.fallback(_aupdate, self, **kwargs)
    db = await _writer(self, update=True)
    if db is None:
        return await _worker_update(self, kwargs)
    try:
        statement = _update_sql(
            self, db.wrapper, kwargs, in_transaction=isinstance(db.pool, _orm_transaction._TransactionPool)
        )
    except SynchronousOnlyOperation:
        if _owns_adapters(db.wrapper):
            raise
        statement = None
    if statement is None:
        return await _worker_update(self, kwargs)
    sql, params = statement
    # Outside the fallback block: a cancelled or failed write must never be replayed.
    count = await db.pool.command(db.wrapper, sql, params) if sql else 0
    if count is None:
        # Acquisition refused the slot before the command was sent.
        _check_prepared_retry(db.wrapper)
        return await _worker_update(self, kwargs)
    self._result_cache = None
    return count


aupdate.alters_data = True


def _insert_fields(
    queryset: QuerySet, objs: list, *, keep_pk: bool = False, allow_db_defaults: bool = False
) -> list | None:
    """Bulk creates partition by primary key after Django prepares the objects."""
    opts = queryset.model._meta
    if (
        opts.parents
        or opts.order_with_respect_to
        or queryset.model.__getattribute__ is not object.__getattribute__
        or queryset.model._prepare_related_fields_for_save is not Model._prepare_related_fields_for_save
        or queryset.model._is_pk_set is not Model._is_pk_set
        or queryset.model.get_deferred_fields is not Model.get_deferred_fields
        or queryset.model.__setattr__ is not Model.__setattr__
        or type(opts.pk) not in (AutoField, BigAutoField, SmallAutoField)
        or not safe_value(opts.pk, sql_only=True)
        or opts.pk.has_default()
        or (not allow_db_defaults and list(opts.db_returning_fields) != [opts.pk])
    ):
        return None
    fields = opts.concrete_fields
    if any(
        (type(field).__module__ != "django.db.models.fields" and type(field) not in (ForeignKey, OneToOneField))
        or not safe_value(field, sql_only=True)
        or field.generated
        or "pre_save" in vars(field)
        or (field.has_db_default() and (not allow_db_defaults or field.primary_key))
        for field in fields
    ):
        return None
    if any(
        type(obj) is not queryset.model
        or not {"_is_pk_set", "get_deferred_fields", "_prepare_related_fields_for_save"}.isdisjoint(vars(obj))
        or obj.get_deferred_fields()
        or (obj.pk is not None and type(obj.pk) is not int)
        for obj in objs
    ):
        return None
    if keep_pk or objs[0]._is_pk_set():
        return list(fields)
    return [field for field in fields if field is not opts.pk]
