"""Execute Django's ordinary CASCADE plans on a single PostgreSQL lease."""

from __future__ import annotations

from collections import Counter

from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db import NotSupportedError
from django.db.models import CASCADE, DO_NOTHING, ForeignKey, Model, OneToOneField, QuerySet
from django.db.models.deletion import Collector, get_candidate_relations_to_delete
from django.db.models.query import ModelIterable
from django.db.models.signals import post_delete, post_init, pre_delete, pre_init
from django.db.models.sql import DeleteQuery
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE

from . import _orm_transaction
from ._orm_eligibility import safe_filters
from ._orm_queryset import standard_manager


def supported(qs: QuerySet, collector: Collector) -> bool:
    """Collection must need only the root read and fast deletes of related rows."""
    model = qs.model
    opts = model._meta
    if (
        opts.parents
        or opts.proxy
        or opts.private_fields
        or type(opts.pk).__module__ != "django.db.models.fields"
        or model.__init__ is not Model.__init__
        or model.__new__ is not Model.__new__
        or model.__hash__ is not Model.__hash__
        or model.__eq__ is not Model.__eq__
        or model.pk is not Model.pk
        or model.__getattribute__ is not Model.__getattribute__
        or model.__setattr__ is not Model.__setattr__
        or getattr(model.from_db, "__func__", None) is not Model.from_db.__func__
        or any(signal.has_listeners(model) for signal in (pre_init, post_init, pre_delete, post_delete))
        or qs._iterable_class is not ModelIterable
        or qs._prefetch_related_lookups
        or qs.query.annotations
        or qs.query.extra
        or qs.query.deferred_loading[0]
        # Django creates these lookups after it collects the objects.
        or not safe_filters(model, (), {"pk__in": ()})
    ):
        return False
    for column in opts.concrete_fields:
        cls = type(column)
        if cls.__module__ != "django.db.models.fields" and cls not in (ForeignKey, OneToOneField):
            return False
        if type(vars(model).get(column.attname)) is not cls.descriptor_class:
            return False
    for relation in get_candidate_relations_to_delete(opts):
        field = relation.field
        if field.remote_field.on_delete is DO_NOTHING:
            continue
        child = relation.related_model
        if (
            field.remote_field.on_delete is not CASCADE
            or type(field) not in (ForeignKey, OneToOneField)
            or field.target_field is not opts.pk
            or not standard_manager(child._base_manager)
            or not collector.can_fast_delete(child, from_field=field)
            or not safe_filters(child, (), {f"{field.name}__in": ()})
        ):
            return False
    return True


def _statement(query: DeleteQuery, using: str) -> tuple | None:
    """Django's compiler sends no DELETE when its predicate cannot match."""
    compiler = query.get_compiler(using=using)
    try:
        sql, params = compiler.as_sql()
    except EmptyResultSet:
        return None
    return query.model._meta.label, sql, params


def _statements(collector: Collector, objects: list[Model]) -> list[tuple] | None:
    """Django groups multiple relations to the same table into one OR filter."""
    if not objects:
        return []
    model = type(objects[0])
    collector.collect(objects)
    statements = []
    for child in collector.fast_deletes:
        query = child.query.chain(DeleteQuery)
        # Collector ignores a missing count from a child's _raw_delete().
        if (statement := _statement(query, collector.using)) is not None:
            statements.append(statement)

    # Collector.delete() sorts the collected set, reverses it, and calls
    # DeleteQuery.delete_batch(). Here there is exactly one non-fast model.
    opts = model._meta
    keys = sorted((obj.pk for obj in collector.data[model]), reverse=True)
    for start in range(0, len(keys), GET_ITERATOR_CHUNK_SIZE):
        query = DeleteQuery(model)
        query.add_filter(f"{opts.pk.attname}__in", keys[start : start + GET_ITERATOR_CHUNK_SIZE])
        # delete_batch() adds each count to its total. Let Django handle a
        # missing count before we send any of the child deletes.
        if (statement := _statement(query, collector.using)) is None:
            return None
        statements.append(statement)
    return statements


async def cascade(
    qs: QuerySet, alias: str, collector: Collector, instance: Model | None
) -> tuple[int, dict[str, int]] | None:
    """Collect, compile every DELETE, then write atomically without replay."""
    qs._db = collector.using = alias
    counts = Counter()
    writing = False
    try:
        async with _orm_transaction.write_transaction(alias) as tx:
            objects = [instance] if instance is not None else await tx.all(qs)
            # A listener may have connected during acquisition or the read.
            if not supported(qs, collector):
                return None
            if (statements := _statements(collector, objects)) is None:
                return None
            writing = True
            for label, sql, params in statements:
                count = await tx.execute(sql, params)
                if count:
                    counts[label] += count
    except (NotSupportedError, SynchronousOnlyOperation):
        if writing:
            raise
        return None
    return sum(counts.values()), dict(counts)
