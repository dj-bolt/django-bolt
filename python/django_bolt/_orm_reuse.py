"""Reuse the inspection of a prebuilt QuerySet while nothing that it read has changed.

Rust takes a snapshot of the complete state of a Query on its second read, and
compares it on each later read. A snapshot needs a rule for each class. Without
a rule, each read makes the full inspection.

Add a class here only after an audit. Read each function that inspects it or its
operands, and find all the state that they read:

* The attributes of the object belong to the snapshot. Each class that they can
  hold also needs a rule. A ``scalar`` must be immutable.
* An ``_OrmGuard`` records itself. ``trace()`` sees only ``unchanged()`` calls, so
  a check of a class, a module or a registry in Python must be a guard, or
  ``_adapters()`` in ``_orm_native.py`` must make it again at each read.
* A guard that fails, or that is not true later, prevents the reuse. If a check also
  accepts another state, use ``holds()`` and make the check again at each read.
* A model, a field of a model or ``USE_TZ`` belongs to ``_live()``.
* All other state must not reach the plan. The active time zone is an example.
  The plan only tells that it needs the zone, and each read finds the zone.

A class of a contrib module needs ``add_node()``, because Bolt must not import the module.
Then add a query with the class to ``test_loop_prebuilt_reuse.py``. Its tests
change each value of the query and compare the next read with Django.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Lock
from types import FunctionType, NoneType
from uuid import UUID
from zoneinfo import ZoneInfo

import django
from django.conf import settings
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    Max,
    Min,
    OrderBy,
    OuterRef,
    Q,
    RowRange,
    StdDev,
    Subquery,
    Sum,
    Value,
    ValueRange,
    Variance,
    When,
    Window,
    functions,
    lookups,
)
from django.db.models.expressions import (
    Col,
    CombinedExpression,
    DurationExpression,
    ExpressionList,
    NegatedExpression,
    OrderByList,
    Ref,
    ResolvedOuterRef,
    Star,
    TemporalSubtraction,
)
from django.db.models.fields import related_lookups
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import NothingNode, WhereNode

from . import _core, _orm_projection, _orm_relations, _orm_schema

if django.VERSION >= (6, 0):
    from django.db.models.aggregates import AggregateFilter, AggregateOrderBy, StringAgg, StringAggDelimiter

    _AGGREGATES = (AggregateFilter, AggregateOrderBy, StringAgg, StringAggDelimiter)
else:
    _AGGREGATES = ()

_RULES = {
    "scalar": (
        *(NoneType, bool, int, float, str, Decimal, UUID),
        *(date, datetime, time, timedelta, timezone, ZoneInfo),
    ),
    "function": (FunctionType,),
    # Query.clone() copies the first two. The other two have no identity in SQL.
    "container": (Query, WhereNode, BaseTable, Join),
    "node": (
        *(Col, Value, CombinedExpression, Case, When, Star, Ref, F, Q, OuterRef, ResolvedOuterRef),
        *(Avg, Count, Max, Min, StdDev, Sum, Variance, *_AGGREGATES),
        *(OrderBy, OrderByList, ExpressionList, Window, RowRange, ValueRange),
        *(functions.CumeDist, functions.DenseRank, functions.FirstValue, functions.Lag, functions.LastValue),
        *(functions.Lead, functions.NthValue, functions.Ntile, functions.PercentRank, functions.Rank),
        functions.RowNumber,
        *(functions.Lower, functions.Upper, functions.Trim, functions.LTrim, functions.RTrim, functions.Length),
        *(functions.Abs, functions.Ceil, functions.Floor, functions.Round, functions.Cast),
        *(functions.Coalesce, functions.NullIf, functions.Greatest, functions.Least),
        *(functions.Concat, functions.ConcatPair, functions.Replace, functions.Reverse, functions.Substr),
        *(functions.Left, functions.Right, functions.LPad, functions.RPad, functions.Repeat),
        *(functions.StrIndex, functions.Chr, functions.Ord),
        *(functions.Sign, functions.Sqrt, functions.Exp, functions.Ln, functions.Mod, functions.Power),
        *(ExpressionWrapper, DurationExpression, TemporalSubtraction, functions.Now),
        *(functions.Extract, functions.ExtractYear, functions.ExtractIsoYear, functions.ExtractQuarter),
        *(functions.ExtractMonth, functions.ExtractWeek, functions.ExtractWeekDay, functions.ExtractIsoWeekDay),
        *(functions.ExtractDay, functions.ExtractHour, functions.ExtractMinute, functions.ExtractSecond),
        *(functions.Trunc, functions.TruncYear, functions.TruncQuarter, functions.TruncMonth, functions.TruncWeek),
        *(functions.TruncDay, functions.TruncDate, functions.TruncTime),
        *(functions.TruncHour, functions.TruncMinute, functions.TruncSecond),
    ),
    # The original arguments can be a QuerySet or a model instance. No inspection reads them.
    "opaque": (
        *(Exists, NegatedExpression, Subquery),
        *(lookups.Exact, lookups.GreaterThan, lookups.GreaterThanOrEqual, lookups.LessThan, lookups.LessThanOrEqual),
        *(lookups.In, lookups.Range, lookups.IsNull, lookups.IExact, lookups.Contains, lookups.IContains),
        *(lookups.StartsWith, lookups.IStartsWith, lookups.EndsWith, lookups.IEndsWith),
        *(lookups.Regex, lookups.IRegex),
        *(lookups.YearExact, lookups.YearGt, lookups.YearGte, lookups.YearLt, lookups.YearLte),
        *(lookups.IntegerFieldExact, lookups.IntegerGreaterThan, lookups.IntegerGreaterThanOrEqual),
        *(lookups.IntegerLessThan, lookups.IntegerLessThanOrEqual),
        *(related_lookups.RelatedExact, related_lookups.RelatedIn, related_lookups.RelatedIsNull),
        *(related_lookups.RelatedGreaterThan, related_lookups.RelatedGreaterThanOrEqual),
        *(related_lookups.RelatedLessThan, related_lookups.RelatedLessThanOrEqual),
        NothingNode,
    ),
    "field": (*_orm_schema._KINDS, *_orm_schema._RELATIONS, *_orm_schema._RELATIONS.values()),
}


def _table():
    rules = [(cls, rule) for rule, classes in _RULES.items() for cls in classes]
    return _core._OrmReuse(rules, WhereNode, Col)


_REUSE = _table()
_LOCK = Lock()


def add_node(cls):
    """Add a class of a contrib module that the application loaded. The new table is empty."""
    global _REUSE
    with _LOCK:
        _RULES["node"] += (cls,)
        _REUSE = _table()


def _live(state, qs):
    """Check the models and fields of a plan again. The caller then checks its lookups and the backend."""
    schema = state.schema
    model = qs.model
    base = schema.base if type(schema) is _orm_relations.RelatedSchema else schema
    if (known := _orm_schema.schema_for(model)) is None:
        # Meta.ordering can follow a relation.
        known = _orm_schema._schema(model, bool(settings.USE_TZ), True)
    loading = qs._query.deferred_loading
    # A statement that selects no column has no schema for the models in these names.
    if loading and loading[0] and state.plan.loading is None and not _orm_projection.named(base, *loading):
        return False
    return (
        known is base
        and schema.resolves_fields()
        and schema.accepts(())
        and (not state.subqueries or all(inner.schema.resolves_fields() for inner, _, _ in state.subqueries))
    )


def read(qs, terminal, build):
    """Return ``build(qs, terminal, repeated)``, or its earlier result for the same state."""
    return _REUSE.read(qs._query, (qs.model, qs._fields, qs._iterable_class), terminal, build, _live, qs)


def repeated(query, terminal):
    """Tell if the next read of this query can reuse a plan."""
    return _REUSE.repeated(query, terminal)


def clear():
    _REUSE.clear()
