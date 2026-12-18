"""Deletes authorized by Django's deletion collector."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db.models import Model, QuerySet
from django.db.models.deletion import Collector
from django.db.models.sql import DeleteQuery, Query

from . import _orm_cascade, _orm_native, _orm_native_writes, _orm_resolved, _orm_transaction, _orm_writes
from ._orm_eligibility import safe_filters, safe_value
from ._orm_queryset import standard_queryset

_qs_delete = QuerySet.delete
_qs_adelete = QuerySet.adelete
_raw_delete = QuerySet._raw_delete
_model_delete = Model.delete
_model_adelete = Model.adelete


def configure(enabled: bool) -> None:
    for cls, method, original in (
        (QuerySet, adelete, _qs_adelete),
        (Model, adelete_instance, _model_adelete),
    ):
        if enabled and cls.adelete is original:
            cls.adelete = method
        elif not enabled and cls.adelete is method:
            cls.adelete = original


def _prepare_query(qs: QuerySet) -> bool:
    query = qs.query
    if not safe_value(query.where, leased=_orm_transaction.active_atomic() is not None):
        return False
    # QuerySet.delete() clears these before collecting related objects.
    query.select_for_update = False
    query.select_related = False
    query.clear_ordering(force=True)
    return True


def _delete_sql(qs: QuerySet, instance: Model | None, wrapper: Any) -> tuple[str, Any] | None:
    filters = None
    if instance is not None:
        key = f"{qs.model._meta.pk.attname}__in"
        filters = {key: [instance.pk]}
    statement = _orm_native_writes.compile_delete(qs, wrapper, filters=filters)
    if statement is not None:
        return statement
    if filters is None:
        if not _prepare_query(qs):
            return None
        query = qs.query.chain(DeleteQuery)
    else:
        # Match DeleteQuery.delete_batch() for a single primary key.
        if not safe_filters(qs.model, (), filters):
            return None
        query = DeleteQuery(qs.model)
        query.add_filter(key, filters[key])
    return _orm_resolved.render(
        query.get_compiler(using=wrapper.alias), in_transaction=_orm_transaction.active_atomic() is not None
    )


async def _delete(qs: QuerySet, origin: QuerySet | Model) -> tuple[int, dict[str, int]] | None:
    """None is safe to fall back. Never catch failures from the command."""
    # can_fast_delete() only checks model metadata and signal listeners.
    # Reject unsupported relations before routing or opening a loop connection.
    instance = origin if isinstance(origin, Model) else None
    collector = Collector(using=qs._db, origin=origin)
    target = instance if instance is not None else qs
    fast = collector.can_fast_delete(target)
    if not fast and (QuerySet._raw_delete is not _raw_delete or not _orm_cascade.supported(qs, collector)):
        return None
    db = await _orm_writes._writer(qs)
    if db is None:
        return None
    if not fast:
        if instance is None and not _prepare_query(qs):
            return None
        return await _orm_cascade.cascade(qs, db.pool.alias, collector, instance)
    # A connection_created receiver can register a listener during preparation.
    if not collector.can_fast_delete(target):
        return None
    try:
        statement = _delete_sql(qs, instance, db.wrapper)
    except EmptyResultSet:
        statement = "", ()
    except SynchronousOnlyOperation:
        return None
    if statement is None:
        return None
    sql, params = statement
    count = await db.pool.command(db.wrapper, sql, params) if sql else 0
    if count is None:
        return None
    return count, {qs.model._meta.label: count} if count or instance is not None else {}


def _can_delete(qs: QuerySet) -> bool:
    if (state := _orm_native.pending(qs)) is not None and not state.plan.has_annotations:
        return state.combinator is None and not state.plan.is_sliced and not state.plan.distinct_fields
    query = qs.query
    return type(query) is Query and not query.combinator and not query.is_sliced and not query.distinct_fields


async def adelete(self: QuerySet) -> tuple[int, dict[str, int]]:
    if (
        standard_queryset(self)
        and QuerySet.delete is _qs_delete
        and QuerySet._raw_delete is _raw_delete
        and _can_delete(self)
        and self._fields is None
        and getattr(self, "_cloning_enabled", True)
    ):
        # Only the clone is routed for writes, including when the source
        # already has a result cache.
        result = await _delete(self._chain(), self)
        if result is not None:
            self._result_cache = None
            return result
    return await _orm_transaction.fallback(_qs_adelete, self)


adelete.alters_data = True
adelete.queryset_only = True


async def adelete_instance(
    self: Model, using: str | None = None, keep_parents: bool = False
) -> tuple[int, dict[str, int]]:
    model = type(self)
    opts = model._meta
    field = opts.pk
    if (
        model.delete is _model_delete
        and model.__getattribute__ is Model.__getattribute__
        and model.__setattr__ is Model.__setattr__
        and model.__hash__ is Model.__hash__
        and model.pk is Model.pk
        and model._is_pk_set is Model._is_pk_set
        and "delete" not in vars(self)
        and "_is_pk_set" not in vars(self)
        and not opts.parents
        and not opts.proxy
        and type(field).__module__ == "django.db.models.fields"
        and type(vars(model).get(field.attname)) is type(field).descriptor_class
        and field.attname in vars(self)
        and self._is_pk_set()
    ):
        # The collector adds instances to a set. Preserve its rejection of
        # unhashable primary keys before sending anything.
        hash(self)
        qs = QuerySet(model=model, using=using, hints={"instance": self})
        result = await _delete(qs, self)
        if result is not None:
            setattr(self, field.attname, None)
            return result
    return await _orm_transaction.fallback(_model_adelete, self, using=using, keep_parents=keep_parents)


adelete_instance.alters_data = True
