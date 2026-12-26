"""Reuse the inspection of a prebuilt QuerySet while nothing that it read has changed.

Rust takes a snapshot of the complete state of a Query on its second read, and
compares it on each later read. A snapshot needs a rule for each class. Without
a rule, each read makes the full inspection.

Add a class here only if a guard, ``_live()`` or the final check of the plan
covers all other state that its inspection reads. The current time zone, a
setting or a lookup registry is such state.
"""

from __future__ import annotations

from datetime import date, time, timedelta
from decimal import Decimal
from types import FunctionType, NoneType
from uuid import UUID

import django
from django.conf import settings
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    F,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
    When,
    functions,
    lookups,
)
from django.db.models.expressions import Col, CombinedExpression, NegatedExpression, Ref, ResolvedOuterRef, Star
from django.db.models.fields import related_lookups
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode

from . import _core, _orm_relations, _orm_schema

if django.VERSION >= (6, 0):
    from django.db.models.aggregates import AggregateFilter

    _FILTERS = (AggregateFilter,)
else:
    _FILTERS = ()

_RULES = {
    "scalar": (NoneType, bool, int, float, str, Decimal, date, time, timedelta, UUID),
    "function": (FunctionType,),
    # Query.clone() copies the first two. The other two have no identity in SQL.
    "container": (Query, WhereNode, BaseTable, Join),
    "node": (
        *(Col, Value, CombinedExpression, Case, When, Star, Ref, F, Q, OuterRef, ResolvedOuterRef),
        *(Avg, Count, Max, Min, Sum, *_FILTERS),
        *(functions.Lower, functions.Upper, functions.Trim, functions.LTrim, functions.RTrim, functions.Length),
        *(functions.Abs, functions.Ceil, functions.Floor, functions.Round, functions.Cast),
        *(functions.Coalesce, functions.NullIf, functions.Greatest, functions.Least),
    ),
    # The original arguments can be a QuerySet or a model instance. No inspection reads them.
    "opaque": (
        *(Exists, NegatedExpression, Subquery),
        *(lookups.Exact, lookups.GreaterThan, lookups.GreaterThanOrEqual, lookups.LessThan, lookups.LessThanOrEqual),
        *(lookups.In, lookups.Range, lookups.IsNull, lookups.IExact, lookups.Contains, lookups.IContains),
        *(lookups.StartsWith, lookups.IStartsWith, lookups.EndsWith, lookups.IEndsWith),
        *(lookups.IntegerFieldExact, lookups.IntegerGreaterThan, lookups.IntegerGreaterThanOrEqual),
        *(lookups.IntegerLessThan, lookups.IntegerLessThanOrEqual),
        *(related_lookups.RelatedExact, related_lookups.RelatedIn, related_lookups.RelatedIsNull),
        *(related_lookups.RelatedGreaterThan, related_lookups.RelatedGreaterThanOrEqual),
        *(related_lookups.RelatedLessThan, related_lookups.RelatedLessThanOrEqual),
        NothingNode,
    ),
    "field": (*_orm_schema._KINDS, *_orm_schema._RELATIONS, *_orm_schema._RELATIONS.values()),
}
_REUSE = _core._OrmReuse([(cls, rule) for rule, classes in _RULES.items() for cls in classes], WhereNode, Col)


def _live(state, qs):
    """Check the models and fields of a plan again. The caller then checks its lookups and the backend."""
    schema = state.schema
    model = qs.model
    base = schema.base if type(schema) is _orm_relations.RelatedSchema else schema
    if (known := _orm_schema.schema_for(model)) is None:
        # Meta.ordering can follow a relation.
        known = _orm_schema._schema(model, bool(settings.USE_TZ), True)
    return (
        known is base
        and schema.resolves_fields()
        and schema.accepts(())
        and (not state.subqueries or all(inner.schema.resolves_fields() for inner, _, _ in state.subqueries))
    )


def read(qs, terminal, build):
    """Return ``build(qs, terminal, repeated)``, or its earlier result for the same state."""
    return _REUSE.read(qs._query, (qs.model, qs._fields, qs._iterable_class), terminal, build, _live, qs)


clear = _REUSE.clear
repeated = _REUSE.repeated
