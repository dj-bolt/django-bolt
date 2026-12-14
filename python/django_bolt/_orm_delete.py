"""Deletes authorized by Django's deletion collector."""

from __future__ import annotations

from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db import connections
from django.db.models import Model, QuerySet
from django.db.models.deletion import Collector
from django.db.models.sql import DeleteQuery, Query

from . import _orm_cascade, _orm_transaction, _orm_writes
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
    pool = await _orm_writes._writer(qs)
    if pool is None:
        return None
    if instance is None:
        if not safe_value(qs.query.where):
            return None
        # QuerySet.delete() clears these before collecting related objects.
        qs.query.select_for_update = False
        qs.query.select_related = False
        qs.query.clear_ordering(force=True)
    if not fast:
        return await _orm_cascade.cascade(qs, pool.alias, collector, instance)
    # A connection_created receiver can register a delete listener during preparation.
    if not collector.can_fast_delete(target):
        return None
    try:
        if instance is None:
            query = qs.query.chain(DeleteQuery)
        else:
            # Match DeleteQuery.delete_batch() for a single primary key.
            key = f"{qs.model._meta.pk.attname}__in"
            values = [instance.pk]
            if not safe_filters(qs.model, (), {key: values}):
                return None
            query = DeleteQuery(qs.model)
            query.add_filter(key, values)
        sql, params = query.get_compiler(using=pool.alias).as_sql()
    except EmptyResultSet:
        count = 0
    except SynchronousOnlyOperation:
        return None
    else:
        count = await pool.command(connections[pool.alias], sql, params)
        if count is None:
            return None
    return count, {qs.model._meta.label: count} if count or instance is not None else {}


async def adelete(self: QuerySet) -> tuple[int, dict[str, int]]:
    if (
        standard_queryset(self)
        and QuerySet.delete is _qs_delete
        and QuerySet._raw_delete is _raw_delete
        and type(self.query) is Query
        and not self.query.combinator
        and not self.query.is_sliced
        and not self.query.distinct_fields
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
