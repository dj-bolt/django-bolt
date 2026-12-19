"""Build a single-use plan from the current state of a filtered or projected QuerySet.

Django can share lookups between clones. Read the live operands, ordering
and limits for each operation, without attaching anything to the caller's
Query. On a miss, Django still constructs the query and result metadata.
"""

from __future__ import annotations

import sys

from django.db.models import ForeignKey, ForeignObject, OneToOneField, Q, expressions
from django.db.models.expressions import Col
from django.db.models.options import Options
from django.db.models.sql import query as sql_query
from django.db.models.sql import where
from django.db.models.sql.compiler import PositionRef
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode
from django.utils.functional import cached_property

from . import _core, _orm_projection, _orm_root, _orm_schema
from ._orm_eligibility import _COMPILERS, _ORDER_HOOKS, _SQL, standard_compiler
from ._orm_hooks import constants, django_hooks, original

_COMPILER = _COMPILERS[Query]
_HOOKS = _core._OrmGuard(
    (
        constants(vars(expressions), Col=Col),
        constants(vars(sql_query), Query=Query),
        constants(vars(where), WhereNode=WhereNode),
        *django_hooks((_COMPILER,), ("collapse_group_by",)).values(),
        *(
            constants(vars(owner), ("query", "connection", "quote_cache", "select", "elide_empty"))
            for owner in _COMPILER.__mro__[:-1]
        ),
        *django_hooks((Col, PositionRef), ("__init__", "__eq__", "__setattr__")).values(),
        constants(
            vars(ForeignObject),
            foreign_related_fields=original(ForeignObject, "foreign_related_fields", cached_property),
        ),
        *(constants(vars(owner), ("foreign_related_fields",)) for owner in (ForeignKey, OneToOneField)),
        constants(
            vars(Options),
            ("db_table", "model", "ordering", "local_fields", "pk"),
            label=original(Options, "label", property),
            concrete_fields=original(Options, "concrete_fields", cached_property),
        ),
    )
)


def _local_table(data, table, filtered):
    # Foreign-key predicates may leave trimmed joins. Only the base
    # table can contribute SQL, including during ORDER BY resolution.
    aliases, refs, tables = data["alias_map"], data["alias_refcount"], data["table_map"]
    if (
        not len(aliases) == len(refs) == len(tables)
        or next(iter(aliases), None) is not table
        or data.get("base_table", table) is not table
    ):
        return False
    for mapping in (refs, tables, aliases):
        for key in mapping:
            if type(key) is not str:
                return False
    for key in data["used_aliases"]:
        if key is not table:
            return False
    if filtered or "_lookup_joins" in data:
        if type(path := data.get("_lookup_joins")) is not list or next(iter(path), None) is not table:
            return False
        for key in path:
            if type(key) is not str or key not in aliases:
                return False
    for key, entry in aliases.items():
        if (
            type(count := refs.get(key)) is not int
            or type(names := tables.get(key)) is not list
            or len(names) != 1
            or next(iter(names), None) is not key
        ):
            return False
        if key is table:
            if (
                type(entry) is not BaseTable
                or count <= 0
                or type(attrs := vars(entry)) is not dict
                or len(attrs) != 2
                or attrs.get("table_name") is not table
                or attrs.get("table_alias") is not table
            ):
                return False
        elif type(entry) is not Join or count:
            return False
    return True


def _ordered_columns(schema):
    for field, _, _, _ in schema._fields:
        col = field.__dict__.get("cached_col")
        if col is not None and not _orm_projection.ordered_column(col, schema._table, field):
            return False
    return True


def lower(qs, terminal):
    """Lower a concrete query only for operations that would evaluate a clone."""
    if (
        (data := _orm_root.read_state(qs._query, qs.model, filtered=True, projected=qs._fields is not None)) is None
        or not standard_compiler()
        or not _HOOKS.unchanged()
        or not _orm_root.standard_filter()
        or not _SQL[Col].unchanged()
        or not _SQL[WhereNode].unchanged()
        or type(low := data.get("low_mark", 0)) is not int
        or not 0 <= low <= sys.maxsize
        or ((high := data.get("high_mark")) is not None and (type(high) is not int or not low < high <= sys.maxsize))
        or type(order := data.get("order_by", ())) is not tuple
        or type(extra := data.get("extra_order_by", ())) is not tuple
        or extra
        or type(default := data.get("default_ordering", True)) is not bool
        or type(standard := data.get("standard_ordering", True)) is not bool
        or (not (children := vars(data["where"])["children"]) and qs._fields is None)
        or (schema := _orm_schema.schema_for(qs.model)) is None
        or (not qs._fields and not schema.names)
        or (qs._fields is None and schema.conversions)
        or not _local_table(data, schema._table, children)
        or not schema.resolves_fields()
        # Django has already resolved each lookup. Check the live classes
        # below, even if a newer registration would now choose another one.
        or not schema.accepts(())
    ):
        return None
    plan = schema.plan
    if children:
        plan = plan.filter_resolved(Q, schema._checks, children, _orm_schema.TERMINAL_COMPARISONS, schema._targets)
        if plan is None:
            return None
    ordered = order or schema._ordering or terminal in ("first", "last", "earliest", "latest")
    if ordered and not _ORDER_HOOKS.unchanged():
        return None
    if qs._fields is not None:
        if not _orm_projection.matches(qs, data, schema, ordered):
            return None
        if (plan := plan.project(qs._fields)) is None:
            return None
    elif ordered and not _ordered_columns(schema):
        return None
    if order or not default:
        for key in order:
            if type(key) is not str:
                return None
        if (plan := plan.order_by(order)) is None:
            return None
    if not standard and (plan := plan.reverse()) is None:
        return None
    if (low or high is not None) and (plan := plan.slice(low, high)) is None:
        return None
    return schema, plan
