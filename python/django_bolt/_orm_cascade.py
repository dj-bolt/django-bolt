"""Execute Django's ordinary CASCADE plans on a single PostgreSQL lease."""

from __future__ import annotations

from collections import Counter

from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db import NotSupportedError, connections
from django.db.models import CASCADE, DO_NOTHING, ForeignKey, Model, OneToOneField, Q, QuerySet
from django.db.models import base as model_module
from django.db.models import query as queryset_module
from django.db.models.deletion import Collector, get_candidate_relations_to_delete
from django.db.models.expressions import Col
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.query import ModelIterable
from django.db.models.signals import post_delete, post_init, pre_delete, pre_init
from django.db.models.sql import DeleteQuery, Query
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE
from django.db.models.sql.where import WhereNode

from . import _core, _orm_native, _orm_native_writes, _orm_resolved, _orm_transaction
from ._orm_eligibility import can_compile_query, safe_filters
from ._orm_hooks import constants, django_hooks, standard_q
from ._orm_queryset import standard_manager, standard_queryset

# These methods can change the deletion set after routing. Both direct
# and cascading deletes skip parts of Django's collector.
standard_delete = _core._OrmGuard(
    (
        constants(vars(model_module), Collector=Collector),
        constants(vars(queryset_module), Collector=Collector),
        *django_hooks((QuerySet,), ("_raw_delete",)).values(),
        *django_hooks((Collector,), ("__init__", "collect", "delete", "add", "sort", "instances_with_model")).values(),
        *django_hooks((DeleteQuery,), ("delete_batch", "do_query", "clear_where")).values(),
    )
).unchanged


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


def _related_filter(child: QuerySet, parent: type[Model]) -> Q | dict | None:
    """Keep Django's normalized keys and grouping. Decline any extra conditions."""
    query = child.query
    opts = child.model._meta
    where = query.where
    if (
        type(query) is not Query
        or query.model is not child.model
        or query.combinator
        or query.is_sliced
        or query.annotations
        or query.extra
        or query.extra_tables
        or query.base_table != opts.db_table
        or any(count and name != opts.db_table for name, count in query.alias_refcount.items())
        or type(where) is not WhereNode
        or where.negated
        or where.connector != Q.AND
        or len(where.children) != 1
        or not can_compile_query(query)
    ):
        return None
    condition = where.children[0]
    if type(condition) is WhereNode:
        if condition.negated or condition.connector != Q.OR or not condition.children:
            return None
        terms = condition.children
    else:
        terms = where.children

    lookups = []
    for term in terms:
        if (
            type(term) is not RelatedIn
            or term.bilateral_transforms
            or type(term.rhs) is not list
            or not term.rhs
            or type(column := term.lhs) is not Col
            or column.alias != opts.db_table
            or type(field := column.target) not in (ForeignKey, OneToOneField)
            or column.output_field is not field
            or field.model is not child.model
            or opts._forward_fields_map.get(field.name) is not field
            or field.target_field is not parent._meta.pk
            or field.remote_field.on_delete is not CASCADE
        ):
            return None
        lookups.append((f"{field.name}__in", term.rhs))
    if len(lookups) == 1:
        return dict(lookups)
    if not standard_q():
        return None
    return Q(*lookups, _connector=Q.OR)


def raw_delete_query(query: Query) -> DeleteQuery:
    # Match QuerySet._raw_delete(). Query.chain() would also run a
    # DeleteQuery._setup_query() hook that Django never calls here.
    clone = query.clone()
    clone.__class__ = DeleteQuery
    return clone


def _child_delete(child, model, wrapper):
    # Collector passes model instances to RelatedIn. Use the resulting key
    # lists only after Django has resolved and validated every related field.
    if _orm_native.enabled and standard_queryset(child) and child._db == wrapper.alias:
        filters = _related_filter(child, model)
        if filters is not None:
            base = QuerySet(model=child.model, using=wrapper.alias)
            statement = _orm_native_writes.compile_delete(base, wrapper, filters=filters)
            if statement is not None:
                return statement
    return _statement(raw_delete_query(child.query), wrapper.alias)


def _statement(query: DeleteQuery, using: str) -> tuple:
    """Django's compiler sends no DELETE when its predicate cannot match."""
    compiler = query.get_compiler(using=using)
    try:
        return _orm_resolved.render(compiler)
    except EmptyResultSet:
        return "", ()


def _statements(collector: Collector, objects: list[Model]) -> list[tuple] | None:
    """Compile in the collector's dependency order, before sending the first DELETE."""
    if not objects:
        return []
    model = type(objects[0])
    collector.collect(objects)
    wrapper = connections[collector.using]
    statements = []
    for child in collector.fast_deletes:
        sql, params = _child_delete(child, model, wrapper)
        # Collector ignores a missing count from a child's _raw_delete().
        if sql:
            statements.append((child.model._meta.label, sql, params))

    # Collector.delete() sorts the collected set, reverses it, and calls
    # DeleteQuery.delete_batch(). Here there is exactly one non-fast model.
    opts = model._meta
    keys = sorted((obj.pk for obj in collector.data[model]), reverse=True)
    base = QuerySet(model=model, using=collector.using) if _orm_native.enabled else None
    lookup = f"{opts.pk.attname}__in"
    for start in range(0, len(keys), GET_ITERATOR_CHUNK_SIZE):
        batch = keys[start : start + GET_ITERATOR_CHUNK_SIZE]
        statement = None
        if base is not None:
            statement = _orm_native_writes.compile_delete(base, wrapper, filters={lookup: batch})
        if statement is None:
            query = DeleteQuery(model)
            query.add_filter(lookup, batch)
            statement = _statement(query, collector.using)
        sql, params = statement
        # delete_batch() adds each count to its total. Let Django handle a
        # missing count before we send any of the child deletes.
        if not sql:
            return None
        statements.append((opts.label, sql, params))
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
            if not standard_delete() or not supported(qs, collector):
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
