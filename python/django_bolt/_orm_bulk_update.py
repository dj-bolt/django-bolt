"""Atomic bulk updates for the optional PostgreSQL loop writer."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import (
    EmptyResultSet,
    FieldDoesNotExist,
    FieldError,
    SynchronousOnlyOperation,
    ValidationError,
)
from django.db import NotSupportedError
from django.db.models import (
    AutoField,
    BigAutoField,
    Case,
    Expression,
    ForeignKey,
    Model,
    OneToOneField,
    QuerySet,
    SmallAutoField,
    Value,
    When,
)
from django.db.models.functions import Cast
from django.db.models.lookups import In, IntegerFieldExact
from django.db.models.sql import UpdateQuery

from . import (
    _core,
    _orm_construction,
    _orm_native,
    _orm_native_writes,
    _orm_resolved,
    _orm_schema,
    _orm_transaction,
    _orm_writes,
)
from ._orm_bulk_expressions import _LiteralCase, _LiteralCast, _PreparedIn
from ._orm_eligibility import can_bind, safe_value
from ._orm_hooks import configure_method, django_hooks, original
from ._orm_queryset import standard_queryset

_bulk_update = original(QuerySet, "bulk_update")
_abulk_update = QuerySet.abulk_update
_BATCH_METHODS = _core._OrmGuard(tuple(django_hooks((QuerySet,), ("using", "filter", "update")).values()))
_iter = original(QuerySet, "__iter__")
_in_prep = In.get_prep_lookup
_in_db_prep = In.get_db_prep_lookup
_in_batch = In.batch_process_rhs
_exact = _orm_schema._LOOKUP_CLASSES[IntegerFieldExact]


def configure(enabled: bool) -> None:
    configure_method(QuerySet, "abulk_update", _abulk_update, abulk_update, enabled=enabled)


def _keys(pk: Any, pks: list, wrapper: Any) -> list | None:
    # A simple CASE bypasses the exact lookup in each of Django's WHEN conditions.
    if (
        type(pk) not in (AutoField, BigAutoField, SmallAutoField)
        or pk.get_lookup("exact") is not IntegerFieldExact
        or _exact is None
        or not _exact.unchanged()
    ):
        return None
    low, high = wrapper.ops.integer_field_range(pk.get_internal_type())
    if not all(type(value) is int and low <= value <= high for value in pks):
        return None
    return [pk.get_db_prep_value(value, connection=wrapper) for value in pks]


def _assignment(field: Any, items: tuple, pks: list, keys: list | None) -> Expression:
    values = [getattr(obj, field.attname) for obj in items]
    if (
        keys is not None
        and not hasattr(field, "get_placeholder")
        and not hasattr(field, "get_placeholder_sql")
        and all(not hasattr(value, "resolve_expression") for value in values)
    ):
        return _LiteralCase(keys, values, field)
    # Let Django resolve expressions, composite keys and custom lookups.
    cases = [
        When(pk=pk, then=value if hasattr(value, "resolve_expression") else Value(value, output_field=field))
        for pk, value in zip(pks, values, strict=True)
    ]
    return Case(*cases, output_field=field)


def _prepare_items(qs: QuerySet, objs: Any, fields: Any, batch_size: int | None) -> tuple | None:
    if (
        not _BATCH_METHODS.unchanged()
        or not _orm_writes._can_update(qs)
        or QuerySet.bulk_update is not _bulk_update
        or (_orm_native.pending(qs) is None and qs.query.annotations)
        or not getattr(qs, "_cloning_enabled", True)
        or type(fields) not in (tuple, list)
        or not fields
        or not all(type(name) is str for name in fields)
    ):
        return None
    if (
        standard_queryset(objs)
        and QuerySet.__iter__ is _iter
        and (not objs._prefetch_related_lookups or objs._prefetch_done)
    ):
        objs = objs._result_cache
    if type(objs) not in (tuple, list) or not objs:
        return None
    if batch_size is not None and (type(batch_size) is not int or batch_size < 1):
        return None
    model = qs.model
    opts = model._meta
    if (
        model._prepare_related_fields_for_save is not Model._prepare_related_fields_for_save
        or model._is_pk_set is not Model._is_pk_set
        or model.__getattribute__ is not Model.__getattribute__
    ):
        return None
    try:
        resolved = [opts.get_field(name) for name in fields]
    except FieldDoesNotExist:
        return None
    for field in resolved:
        if (
            not safe_value(field, sql_only=True)
            or not field.concrete
            or field.many_to_many
            or field.generated
            or field in opts.pk_fields
            or (type(field).__module__ != "django.db.models.fields" and type(field) not in (ForeignKey, OneToOneField))
            or (field.is_relation and type(field.target_field).__module__ != "django.db.models.fields")
        ):
            return None
    items = tuple(objs)
    if any(
        type(obj) is not model
        or not {"_is_pk_set", "_prepare_related_fields_for_save"}.isdisjoint(vars(obj))
        or not obj._is_pk_set()
        for obj in items
    ) or not _orm_writes._safe_rows(items, (*opts.pk_fields, *resolved)):
        return None
    for obj in items:
        obj._prepare_related_fields_for_save(operation_name="bulk_update", fields=resolved)
    return items, resolved


def _statement(qs: QuerySet, wrapper: Any, items: tuple, fields: list) -> tuple | None:
    """Compile one Django batch, keeping its original order and duplicates."""
    try:
        pks = [obj.pk for obj in items]
        pk = qs.model._meta.pk
        keys = _keys(pk, pks, wrapper)
        if keys is not None:
            statement = _orm_native_writes.compile_bulk_update(qs, wrapper, items, fields, pks, keys)
            if statement is not None:
                return statement
        updates = {}
        for field in fields:
            value = _assignment(field, items, pks, keys)
            if wrapper.features.requires_casted_case_in_updates:
                cast = _LiteralCast if type(value) is _LiteralCase else Cast
                value = cast(value, output_field=field)
            updates[field.attname] = value
        if (
            keys is not None
            and (source := _orm_construction.filter_source(qs)) is not None
            and not source.where
            and not source.alias_map
            and not source.extra
            and not source._filtered_relations
            and pk.get_lookup("in") is In
            and In.get_prep_lookup is _in_prep
            and In.get_db_prep_lookup is _in_db_prep
            and In.batch_process_rhs is _in_batch
            and "get_db_prep_value" not in vars(pk)
            and "get_prep_value" not in vars(pk)
            and all(type(value) is _LiteralCast for value in updates.values())
        ):
            # A local PK cannot require a join. Build one private UpdateQuery
            # instead of cloning for using(), filter() and update() in turn.
            query = source.chain(UpdateQuery)
            alias = query.get_initial_alias()
            query.where.add(_PreparedIn(pk.get_col(alias), keys), "AND")
            query.add_update_values(updates)
            if query.related_updates:
                return None
            query.clear_select_clause()
            return _orm_resolved.render(
                query.get_compiler(using=wrapper.alias), in_transaction=_orm_transaction.active_atomic() is not None
            )
        filtered = qs.using(wrapper.alias).filter(pk__in=pks)
        return _orm_writes._update_sql(
            filtered, wrapper, updates, bulk=True, in_transaction=_orm_transaction.active_atomic() is not None
        )
    except EmptyResultSet:
        return "", ()
    except SynchronousOnlyOperation:
        if _orm_writes._owns_adapters(wrapper):
            raise
        return None


async def abulk_update(self: QuerySet, objs: Any, fields: Any, batch_size: int | None = None) -> int:
    """Keep Django's batch boundaries and run all statements on a single connection."""

    async def fallback() -> int:
        return await _orm_transaction.fallback(_abulk_update, self, objs, fields, batch_size)

    try:
        batch = _prepare_items(self, objs, fields, batch_size)
    except SynchronousOnlyOperation:
        batch = None
    if batch is None:
        return await fallback()
    items, resolved = batch
    db = await _orm_writes._writer(self)
    if db is None:
        return await fallback()
    pool, wrapper = db
    pk = self.model._meta.pk
    limit = wrapper.ops.bulk_batch_size([pk, pk, *resolved], items)
    size = min(limit, batch_size) if batch_size else limit
    # Django calls using().filter().update() after routing. A router or
    # connection_created receiver can install a filter during setup.
    if size < 1 or not _BATCH_METHODS.unchanged() or not standard_queryset(self):
        return await fallback()
    if size >= len(items):
        statement = _statement(self, wrapper, items, resolved)
        if statement is None:
            return await fallback()
        sql, params = statement
        # A None result is a refused pool slot before send. Never retry on error.
        count = await pool.command(wrapper, sql, params) if sql else 0
        if count is None:
            _orm_writes._check_prepared_retry(wrapper)
            return await fallback()
        return count

    # Validate bindings before BEGIN. If preparation fails, PostgreSQL
    # still gets to report an earlier error on the same transaction.
    statements = []
    preparation_error = None
    for offset in range(0, len(items), size):
        try:
            statement = _statement(self, wrapper, items[offset : offset + size], resolved)
        except (ValueError, TypeError, OverflowError, ValidationError, FieldError) as error:
            if not statements:
                raise
            preparation_error = error
            break
        if statement is None or not can_bind(statement[1], wrapper.Database):
            if statement is not None or statements:
                _orm_writes._check_prepared_retry(wrapper)
            return await fallback()
        if statement[0]:
            statements.append(statement)
    if not statements:
        return 0
    entered = False
    try:
        async with _orm_transaction.write_transaction(pool.alias) as tx:
            entered = True
            total = sum(await tx._batch(statements, rows=False))
            if preparation_error is not None:
                raise preparation_error
    except NotSupportedError:
        if entered:
            raise  # Never replay an UPDATE or an uncertain COMMIT.
        _orm_writes._check_prepared_retry(wrapper)
        return await fallback()
    return total


abulk_update.alters_data = True
