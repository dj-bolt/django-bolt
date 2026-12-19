"""Resolve the key filters Django adds to joined and inherited UPDATEs."""

from __future__ import annotations

from copy import copy

from django.core.exceptions import FieldError, ValidationError
from django.db import models
from django.db.models.base import ModelBase
from django.db.models.fields.related_lookups import RelatedIn
from django.db.models.lookups import In
from django.db.models.options import Options
from django.db.models.sql import Query, UpdateQuery
from django.db.models.sql.constants import MULTI

from . import _core
from ._orm_eligibility import (
    _FIELDS,
    _ORDER_CONDITIONS,
    _alias_lookup,
    _order_references,
    _registered,
    _standard_sql,
    can_compile,
    safe_value,
)
from ._orm_hooks import django_hooks

# The selector yields raw scalar keys. JSON, array and custom adapters
# require separate checks before their values reach a generated lookup.
_KEY_FIELDS = frozenset(cls for cls in _FIELDS if cls.__module__ == models.Field.__module__ and cls is not models.Field)
_JOINED_UPDATE = _core._OrmGuard(
    tuple(
        django_hooks(
            (Query, UpdateQuery),
            (
                "chain",
                "clone",
                "clear_ordering",
                "add_fields",
                "clear_where",
                "add_filter",
                "add_q",
                "build_filter",
                "build_lookup",
                "resolve_lookup_value",
                "solve_lookup_type",
                "resolve_expression",
            ),
        ).values()
    )
)
_METHODS = _core._OrmGuard(
    (
        *django_hooks((Options,), ("get_base_chain", "get_path_to_parent")).values(),
        *django_hooks(
            (UpdateQuery,),
            (
                "chain",
                "add_fields",
                "get_related_updates",
                "clear_where",
                "clear_ordering",
                "add_filter",
                "reset_refcounts",
            ),
        ).values(),
    )
)


class _ParentKeys:
    """The selected rows may identify different parents by different keys."""

    __slots__ = ("columns", "select")

    def __init__(self, select, columns):
        self.columns = columns
        self.select = select

    def fetch(self, compiler):
        # This is the usual Django execution entry point. Interception uses
        # the owning connection, including inside a synchronous transaction.
        query = compiler.query
        groups = [[] for _ in range(max(self.columns.values()) + 1)]
        for batch in self.select.execute_sql(MULTI):
            for index, values in enumerate(groups):
                values.extend(row[index] for row in batch)
        keys = groups[0]
        query.related_ids = {parent: groups[index] for parent, index in self.columns.items()}
        refcounts = query.alias_refcount.copy()
        query.clear_where()
        query.add_filter("pk__in", keys)
        query.reset_refcounts(refcounts)
        if not safe_value(query.where, sql_only=True):
            raise ValueError("The inherited UPDATE changed its validated key predicate.")
        return query.where


def _key_predicate(query, keys, *, leased=False):
    """Resolve pk__in on a private query, preserving Django's alias precedence."""
    if not _JOINED_UPDATE.unchanged() or not _ORDER_CONDITIONS.unchanged():
        return None
    # The first matching annotation wins. A lone pk__in annotation
    # turns this into an exact lookup, even for a subquery RHS.
    for name, lookup in (("pk", "in"), ("pk__in", "exact")):
        if name not in query.annotations:
            continue
        expr = query.annotations[name]
        deferred = {}
        if not _alias_lookup(expr, (lookup,), False, set(), deferred, resolved_column=True):
            return None
        if deferred:
            # The checked expression may still need Django to infer its
            # type. Validate that field's live lookup before constructing it.
            _ = expr.output_field
            if not _alias_lookup(expr, (lookup,), False, set(), None):
                return None
        break
    outer = query.clone()
    outer.table_map = {name: aliases.copy() for name, aliases in outer.table_map.items()}
    outer.clear_where()
    outer.add_filter("pk__in", keys)
    return outer.where if safe_value(outer.where, sql_only=True, leased=leased) else None


def joined_where(query, leased=False):
    """Build the outer condition without executing or compiling the key SELECT."""
    if not _JOINED_UPDATE.unchanged():
        return None
    # Resolving the inner query relabels its WHERE and annotations. Check
    # the same copy and reference hooks as late ORDER BY expressions.
    if any(
        _order_references(term, query.model, query.annotations, all_fields=True) != {}
        for term in (query.where, *query.annotations.values())
    ):
        return None
    inner = query.chain(Query)
    inner.table_map = {name: aliases.copy() for name, aliases in inner.table_map.items()}
    inner.select_related = False
    inner.clear_ordering(force=True)
    inner.extra = {}
    inner.select = []
    inner.add_fields([query.model._meta.pk.name])
    return _key_predicate(query, inner, leased=leased)


def _key_field(meta):
    """Follow a shared key to its field adapter, checking each IN lookup."""
    seen = set()
    field = meta.pk
    while type(field) in (models.OneToOneField, models.ForeignKey):
        if id(field) in seen or _registered(field, "in") is not RelatedIn:
            return None
        seen.add(id(field))
        field = field.target_field
    if type(field) in _KEY_FIELDS and _registered(field, "in") is In:
        return field
    return None


def worker_query(compiler):
    """Freeze all identifiers in one SELECT before updating any inherited row."""
    query = compiler.query
    if (
        not _METHODS.unchanged()
        or compiler.using is None
        or compiler.using != compiler.connection.alias
        or query.related_ids is not None
        or query.combinator
        or query.is_sliced
        or getattr(compiler, "returning_fields", None)
    ):
        return None
    model = query.model
    meta = model._meta
    if _key_field(meta) is None or not _standard_sql(RelatedIn, set()) or not _standard_sql(In, set()):
        return None
    fields = [meta.pk.name]
    columns = {}
    for parent, changes in query.related_updates.items():
        if (
            type(parent) is not ModelBase
            or not any(parent is base for base in model.__mro__[1:])
            or type(opts := vars(parent).get("_meta")) is not Options
            or opts.abstract
            or _key_field(opts) is None
        ):
            return None
        # The SELECT and parent UPDATE both own a real worker connection.
        # Locking subqueries must still check that connection's autocommit.
        check = copy(compiler)
        check.query = UpdateQuery(parent)
        check.query.values = changes
        if not can_compile(check, leased=True):
            return None
        path = meta.get_path_to_parent(parent)
        if not path or any(
            type(step.join_field) is not models.OneToOneField
            or step.join_field.remote_field.parent_link is not True
            or step.join_field.target_field is not step.to_opts.pk
            for step in path
        ):
            return None
        # Reuse the child's key only along an unbroken primary-key chain.
        # A second concrete parent can have a completely different ID.
        if all(step.join_field.primary_key for step in path):
            columns[parent] = 0
        else:
            columns[parent] = len(fields)
            fields.append(opts.pk.name)

    # Keep the original filters and joins. A Query chained from UpdateQuery
    # also carries write-only attributes that don't belong to the SELECT.
    selector = query.chain(klass=Query)
    selector.table_map = {table: aliases.copy() for table, aliases in selector.table_map.items()}
    for key in ("values", "related_ids", "related_updates"):
        vars(selector).pop(key, None)
    # As in SQLUpdateCompiler.pre_sql_setup(), discard ordering and extra
    # projections only. Hidden annotations, GROUP BY and extra tables can
    # still affect which keys satisfy the original predicate.
    selector.select_related = False
    selector.clear_ordering(force=True)
    selector.extra = {}
    selector.default_cols = False
    selector.select = []
    selector.add_fields(fields)
    select = selector.get_compiler(using=compiler.using)
    if select.connection is not compiler.connection or not can_compile(select, leased=True):
        return None
    try:
        predicate = _key_predicate(query, [])
    except (FieldError, TypeError, ValidationError, ValueError):
        return None
    if predicate is None:
        return None
    source = UpdateQuery(model)
    source.where = predicate
    source.values = query.values
    source.related_updates = query.related_updates
    source._bolt_keys = _ParentKeys(select, columns)
    return source
