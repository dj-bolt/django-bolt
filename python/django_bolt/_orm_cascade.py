"""Execute Django's ordinary CASCADE plans on a single PostgreSQL lease."""

from __future__ import annotations

from collections import Counter, defaultdict
from inspect import getattr_static
from types import FunctionType

from django.core.exceptions import EmptyResultSet, SynchronousOnlyOperation
from django.db import NotSupportedError, connections
from django.db.models import CASCADE, DO_NOTHING, ForeignKey, Manager, Model, OneToOneField, Q, QuerySet
from django.db.models import base as model_module
from django.db.models import deletion as deletion_module
from django.db.models import manager as manager_module
from django.db.models import query as queryset_module
from django.db.models.base import ModelBase
from django.db.models.deletion import Collector, get_candidate_relations_to_delete
from django.db.models.expressions import Col
from django.db.models.fields import related_lookups
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.query import ModelIterable
from django.db.models.signals import post_delete, post_init, pre_delete, pre_init
from django.db.models.sql import DeleteQuery, Query
from django.db.models.sql.constants import GET_ITERATOR_CHUNK_SIZE
from django.db.models.sql.where import WhereNode

from . import _core, _orm_native, _orm_native_writes, _orm_resolved, _orm_root, _orm_rows, _orm_transaction
from ._orm_eligibility import can_compile_query, ordinary_options, safe_filters
from ._orm_hooks import constants, django_hooks, original, standard_q, stock
from ._orm_queryset import has_routers, standard_manager, standard_queryset

# These methods can change the deletion set after routing. Both direct
# and cascading deletes skip parts of Django's collector.
standard_delete = _core._OrmGuard(
    (
        constants(vars(model_module), Collector=Collector),
        constants(vars(queryset_module), Collector=Collector),
        *django_hooks((QuerySet,), ("_raw_delete",)).values(),
        *django_hooks(
            (Collector,),
            (
                "__init__",
                "collect",
                "delete",
                "add",
                "sort",
                "instances_with_model",
                "can_fast_delete",
                "_has_signal_listeners",
            ),
        ).values(),
        *django_hooks((DeleteQuery,), ("delete_batch", "do_query", "clear_where")).values(),
    )
).unchanged


_nested_hooks = _core._OrmGuard(
    (
        constants(
            vars(deletion_module), CASCADE=CASCADE, get_candidate_relations_to_delete=get_candidate_relations_to_delete
        ),
        *django_hooks((Collector,), ("related_objects", "get_del_batches", "add_dependency")).values(),
        *django_hooks((Manager,), ("get_queryset",)).values(),
        *django_hooks((QuerySet,), ("only", "using", "__bool__", "_fetch_all")).values(),
        *django_hooks((Query,), ("add_immediate_loading",)).values(),
        *django_hooks((RelatedIn,), ("get_prep_lookup", "__init__", "rhs_is_direct_value")).values(),
    )
).unchanged


def _ordinary_child(model) -> bool:
    """Django's ordinary related_objects() returns an unprojected, unfiltered QuerySet."""
    return (
        _nested_hooks()
        and _orm_native._root_active.unchanged()
        and _orm_root.standard_filter()
        and _orm_rows._model_guard.unchanged()
        and standard_q()
        and stock("get_normalized_value", vars(related_lookups).get("get_normalized_value"))
        and not has_routers()
        and type(model) is ModelBase
        and ordinary_options(vars(model).get("_meta"))
        and type(base := model._base_manager) is Manager
        and vars(base).get("model") is model
        and getattr_static(base, "_queryset_class", None) is QuerySet
        and type(proxy := getattr_static(base, "using", None)) is FunctionType
        and proxy.__globals__ is vars(manager_module)
        and getattr(proxy, "__wrapped__", None) is original(QuerySet, "using")
    )


def _ordinary_model(model) -> bool:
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
        or getattr_static(model, "_is_pk_set", None) is not original(Model, "_is_pk_set")
        or model.__getattribute__ is not Model.__getattribute__
        or model.__setattr__ is not Model.__setattr__
        or getattr(model.from_db, "__func__", None) is not Model.from_db.__func__
        or any(signal.has_listeners(model) for signal in (pre_init, post_init, pre_delete, post_delete))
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
    return True


def _branches(model, collector: Collector, *, root: bool):
    """Allow one collected child level, whose own dependents must all be fast deletes."""
    if not _ordinary_model(model):
        return None
    nested, fast = [], defaultdict(list)
    for relation in get_candidate_relations_to_delete(model._meta):
        field = relation.field
        if field.remote_field.on_delete is DO_NOTHING:
            # Django includes these fields in its projection of a collected child.
            if not root and (
                type(field) not in (ForeignKey, OneToOneField) or field.target_field is not model._meta.pk
            ):
                return None
            continue
        child = relation.related_model
        if (
            field.remote_field.on_delete is not CASCADE
            or type(field) not in (ForeignKey, OneToOneField)
            or field.target_field is not model._meta.pk
            or not standard_manager(child._base_manager)
            or not safe_filters(child, (), {f"{field.name}__in": ()})
        ):
            return None
        if collector.can_fast_delete(child, from_field=field):
            fast[child].append(field)
        elif not root or not _ordinary_child(child) or _branches(child, collector, root=False) is None:
            return None
        else:
            nested.append((child, field))
    return nested, fast


def _plan(qs: QuerySet, collector: Collector):
    if qs._iterable_class is not ModelIterable or qs._prefetch_related_lookups:
        return None
    plan = _branches(qs.model, collector, root=True)
    if plan is None or qs.query.annotations or qs.query.extra or qs.query.deferred_loading[0]:
        return None
    return plan


def supported(qs: QuerySet, collector: Collector) -> bool:
    return _plan(qs, collector) is not None


async def _collect(qs: QuerySet, collector: Collector, objects, tx) -> bool:
    """Read children on the current lease. Leave each child's subtree to Django."""
    if not standard_delete() or (plan := _plan(qs, collector)) is None:
        return False
    nested, fast = plan
    if not objects:
        return True
    if not nested:
        collector.collect(objects)
        return True
    new = collector.add(objects)
    for child, field in nested:
        for batch in collector.get_del_batches(new, [field]):
            # Only PK references are accepted. Match Collector.collect()'s
            # projection and preserve its per-field and per-batch ordering.
            children = collector.related_objects(child, [field], batch)
            rows = await tx.all(children.only(child._meta.pk.attname))
            if not standard_delete() or _plan(qs, collector) != plan:
                return False
            if rows:
                CASCADE(collector, field, rows, collector.using)
    for child, fields in fast.items():
        for batch in collector.get_del_batches(new, fields):
            collector.fast_deletes.append(collector.related_objects(child, fields, batch))
    return not collector.field_updates and not collector.restricted_objects


def _related_filter(child: QuerySet, parents) -> Q | dict | None:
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
            or field.remote_field.model not in parents
            or field.target_field is not field.remote_field.model._meta.pk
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


def _child_delete(child, parents, wrapper):
    # Collector passes model instances to RelatedIn. Use the resulting key
    # lists only after Django has resolved and validated every related field.
    if _orm_native.enabled and standard_queryset(child) and child._db == wrapper.alias:
        filters = _related_filter(child, parents)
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


def _statements(collector: Collector) -> list[tuple] | None:
    """Compile in the collector's dependency order, before sending the first DELETE."""
    collector.sort()
    wrapper = connections[collector.using]
    statements = []
    for child in collector.fast_deletes:
        sql, params = _child_delete(child, collector.data, wrapper)
        # Collector ignores a missing count from a child's _raw_delete().
        if sql:
            statements.append((child.model._meta.label, sql, params))

    for model, objects in collector.data.items():
        if not _append_batches(model, objects, statements, wrapper):
            return None
    return statements


def _append_batches(model, objects, statements, wrapper) -> bool:
    # Collector.delete() sorts each set, reverses it, and calls delete_batch().
    opts = model._meta
    keys = sorted((obj.pk for obj in objects), reverse=True)
    base = QuerySet(model=model, using=wrapper.alias) if _orm_native.enabled else None
    lookup = f"{opts.pk.attname}__in"
    for start in range(0, len(keys), GET_ITERATOR_CHUNK_SIZE):
        batch = keys[start : start + GET_ITERATOR_CHUNK_SIZE]
        statement = None
        if base is not None:
            statement = _orm_native_writes.compile_delete(base, wrapper, filters={lookup: batch})
        if statement is None:
            query = DeleteQuery(model)
            query.add_filter(lookup, batch)
            statement = _statement(query, wrapper.alias)
        sql, params = statement
        # delete_batch() adds each count to its total. Let Django handle a
        # missing count before we send any of the child deletes.
        if not sql:
            return False
        statements.append((opts.label, sql, params))
    return True


async def cascade(
    qs: QuerySet, alias: str, collector: Collector, instance: Model | None
) -> tuple[int, dict[str, int]] | None:
    """Collect, compile every DELETE, then write atomically without replay."""
    qs._db = collector.using = alias
    counts = Counter()
    writing = False
    try:
        async with _orm_transaction.write_transaction(alias) as tx:
            # Never run a late model receiver while collecting. A declined
            # delete may still have to read the same objects on Django's thread.
            collecting = tx._collecting
            tx._collecting = True
            try:
                objects = [instance] if instance is not None else await tx.all(qs)
                if not await _collect(qs, collector, objects, tx):
                    return None
            finally:
                tx._collecting = collecting
            if (statements := _statements(collector)) is None:
                return None
            writing = True
            for index, (label, sql, params) in enumerate(statements):
                count = await tx.execute(sql, params)
                # Collector sends post_delete after each collected model's
                # last batch. Never skip a new receiver or replay a DELETE.
                if post_delete.receivers and any(
                    not model._meta.auto_created
                    and post_delete.has_listeners(model)
                    and any(item[0] == model._meta.label for item in statements[index:])
                    for model in collector.data
                ):
                    raise NotSupportedError("A post_delete receiver connected during a cascade.")
                if count:
                    counts[label] += count
    except (NotSupportedError, SynchronousOnlyOperation):
        if writing:
            raise
        return None
    return sum(counts.values()), dict(counts)
