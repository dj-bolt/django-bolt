"""Opt-in PostgreSQL ORM writes on the worker loop."""

from __future__ import annotations

from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import EmptyResultSet, ImproperlyConfigured, SynchronousOnlyOperation
from django.db import NotSupportedError, connections, transaction
from django.db.models import (
    AutoField,
    BigAutoField,
    F,
    ForeignKey,
    JSONField,
    Model,
    OneToOneField,
    QuerySet,
    SmallAutoField,
)
from django.db.models.sql import Query, UpdateQuery
from django.db.models.sql.constants import ROW_COUNT

from . import (
    _core,
    _orm_bulk_update,
    _orm_construction,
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
from ._orm_eligibility import _insert_operands, ordinary_options, safe_value
from ._orm_hooks import configure_method, django_hooks, original
from ._orm_queryset import has_routers, standard_queryset
from ._orm_relations import loaded_assignment

SETTING = "BOLT_ASYNC_ORM_WRITES_ON_LOOP"
_update = original(QuerySet, "update")
_aupdate = QuerySet.aupdate
_bulk_create = original(QuerySet, "bulk_create")
_abulk_create = QuerySet.abulk_create
_MISSING = object()
_JSON_WRITE = _core._OrmGuard(tuple(django_hooks((JSONField,), ("pre_save", "get_default", "has_default")).values()))


def _plain_json(field) -> bool:
    """Keep custom codecs and save hooks on the worker for every batch."""
    if type(field) is not JSONField or not _JSON_WRITE.unchanged():
        return False
    data = vars(field)
    return (
        data.get("encoder") is None
        and data.get("decoder") is None
        and "pre_save" not in data
        and "get_default" not in data
        and "has_default" not in data
    )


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
    configure_method(QuerySet, "aupdate", _aupdate, aupdate, enabled=enabled and supported)
    configure_method(QuerySet, "abulk_create", _abulk_create, abulk_create, enabled=enabled and supported)


async def _writer(queryset: QuerySet) -> async_orm._Database | None:
    # Set before routing, just as QuerySet.update() and bulk_create() do.
    queryset._for_write = True
    return await _prepare_writer(async_orm._query_database(queryset))


async def _insert_writer(queryset: QuerySet) -> tuple[async_orm._Database | None, bool, str | None]:
    """Keep the selected alias even when the operation must finish on a worker."""
    queryset._for_write = True
    loop = async_orm._loop_for_reads()
    if loop is None:
        return None, False, None
    routed = not queryset._db and has_routers()
    try:
        alias = queryset.db
    except SynchronousOnlyOperation:
        return None, False, None
    db = async_orm._database_on(loop, alias)
    # Routers and first-connection receivers can change previously checked save hooks.
    recheck = routed or (db is not None and db.pool.pg_version is None)
    return await _prepare_writer(db), recheck, alias


async def _prepare_writer(db):
    if db is None or not await async_orm._prepare(db.pool, db.wrapper) or not _safe_backend(db.wrapper):
        return None
    return db


def _safe_backend(wrapper):
    # Class overrides also apply on the Django worker. Instance overrides
    # belong to this wrapper and must reach its original Django compiler.
    backend = _orm_postgres._backend(type(wrapper))
    if backend is None:
        return False
    guard, operations, _, _, _, spatial = backend
    return (
        not spatial
        and type(wrapper.ops) is operations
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


def _build_update(queryset: QuerySet, values: dict[str, Any]) -> UpdateQuery | None:
    # A pending plan has no Django Query to clone. Replay it directly
    # into a private UpdateQuery and let Django resolve all assignments.
    state = _orm_native.pending(queryset)
    if state is None:
        query = queryset.query.chain(UpdateQuery)
    elif _orm_native_writes._UPDATE.unchanged() and _orm_native.direct(queryset, rows=False):
        query = state.resolve(UpdateQuery)
    else:
        # Replay into UpdateQuery would skip Lookup.clone() and run a
        # replacement _setup_query() before the filters exist.
        return None
    query.add_update_values(values)
    if query.related_updates:
        return None
    # _can_update() has already ruled out ordering by an annotation.
    query.clear_select_clause()
    return query


def _update_sql(
    queryset: QuerySet,
    wrapper: Any,
    kwargs: dict[str, Any],
    *,
    bulk: bool = False,
    in_transaction: bool = False,
    prepared: UpdateQuery | None = None,
) -> tuple[str, Any] | None:
    """Compile one UPDATE. None means it would take multiple statements."""
    try:
        if prepared is not None:
            if not _safe_backend(wrapper):
                return None
            query = prepared
        else:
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
            if (query := _build_update(queryset, kwargs)) is None:
                return None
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


def _prepare_update(queryset, values):
    # Django copies the WHERE tree and resolves assignments before routing.
    # Copying only the QuerySet would replay update hooks after the router.
    leased = _orm_transaction.active_atomic() is not None
    if (
        not ordinary_options(queryset.model._meta)
        or not _orm_native_writes.standard_update()
        or not _safe_assignments(queryset, values, in_transaction=leased)
    ):
        return None
    if _orm_native.pending(queryset) is None and (
        not _orm_construction.standard_clone(queryset) or not safe_value(queryset._query, sql_only=True, leased=leased)
    ):
        return None
    try:
        return _build_update(queryset, values)
    except SynchronousOnlyOperation:
        return None


@sync_to_async
def _finish_update(queryset, query, route):
    """Finish a prepared update on its worker without a second clone or assignment pass."""
    with transaction.mark_for_rollback_on_error(using=queryset.db if route is None else route[0]):
        return query.get_compiler(queryset.db if route is None else route[1]).execute_sql(ROW_COUNT)


@sync_to_async
def _execute_bound_update(alias, sql, params):
    # A connection receiver can require Django's cursor after the compiler
    # captured the assignment and its target. Run that SQL once with the
    # owner's wrappers. Rebuilding it could pick up later caller mutations.
    with transaction.mark_for_rollback_on_error(using=alias), connections[alias].cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.rowcount


async def _worker_update(queryset, values, prepared=None, route=None):
    if prepared is not None:
        count = await _orm_transaction.fallback(_finish_update, queryset, prepared, route)
    else:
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
    self._for_write = True
    statement = prepared = route = None
    if not self._db and has_routers():
        loop = async_orm._loop_for_reads()
        if loop is None or (prepared := _prepare_update(self, kwargs)) is None:
            return await _worker_update(self, kwargs)
        try:
            # QuerySet.update() asks separately for the rollback and execution aliases.
            route = self.db, self.db
        except SynchronousOnlyOperation:
            return await _worker_update(self, kwargs, prepared)
        db = async_orm._database_on(loop, route[1])
    else:
        db = async_orm._query_database(self)
        if db is not None and db.pool.pg_version is None:
            # Like Django, resolve the assignment and its target before opening
            # a connection. A pending plan has immutable filters. Its local
            # UPDATE needs no server version and can bind its arguments now.
            if _orm_native.pending(self) is not None:
                try:
                    statement = _orm_native_writes.compile_update(self, db.wrapper, kwargs)
                except SynchronousOnlyOperation:
                    if _owns_adapters(db.wrapper):
                        raise
            if statement is None and (prepared := _prepare_update(self, kwargs)) is None:
                return await _worker_update(self, kwargs)
    # A complete native command can open the first connection itself.
    # Otherwise the compiler needs the wrapper's PostgreSQL version.
    if db is None:
        return await _worker_update(self, kwargs, prepared, route)
    bound_before_open = statement is not None
    if statement is None:
        if db.pool.pg_version is None:
            await db.pool.prepare()
        if not async_orm._prepare_wrapper(db.pool, db.wrapper):
            return await _worker_update(self, kwargs, prepared, route)
        try:
            statement = _update_sql(
                self,
                db.wrapper,
                kwargs,
                in_transaction=isinstance(db.pool, _orm_transaction._TransactionPool),
                prepared=prepared,
            )
        except SynchronousOnlyOperation:
            if _owns_adapters(db.wrapper):
                raise
            statement = None
        if statement is None:
            return await _worker_update(self, kwargs, prepared, route)
    sql, params = statement
    # Outside the fallback block: a cancelled or failed write must never be replayed.
    count = await db.pool.command(db.wrapper, sql, params) if sql else 0
    if count is None:
        # Acquisition refused the slot before the command was sent.
        _check_prepared_retry(db.wrapper)
        if not bound_before_open:
            return await _worker_update(self, kwargs, prepared, route)
        count = await _orm_transaction.fallback(_execute_bound_update, db.pool.alias, sql, params)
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
        (
            type(field).__module__ != "django.db.models.fields"
            and type(field) not in (ForeignKey, OneToOneField)
            and not _plain_json(field)
        )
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
