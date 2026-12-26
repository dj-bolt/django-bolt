"""Validate uncorrelated QuerySet operands without evaluating their rows."""

from __future__ import annotations

from types import FunctionType, NoneType

import django
from django.db.models import BooleanField, Lookup, Q, QuerySet, expressions
from django.db.models.options import Options
from django.db.models.query_utils import class_or_instance_method
from django.db.models.sql.datastructures import MultiJoin
from django.db.models.sql.query import JoinPromoter, Query
from django.db.models.sql.where import WhereNode
from django.utils import tree
from django.utils.functional import cached_property

from . import (
    _core,
    _orm_aggregates,
    _orm_correlated,
    _orm_expressions,
    _orm_postgres,
    _orm_relations,
    _orm_resolved_lookups,
    _orm_schema,
    _orm_temporal,
)
from ._orm_hooks import constants, django_hooks, original, stock

if django.VERSION >= (6, 0):
    from django.db.models.aggregates import AggregateFilter, AggregateOrderBy

    _FILTER_NODES = (AggregateFilter, AggregateOrderBy)
else:
    _FILTER_NODES = ()

_GUARD = _core._OrmGuard(
    (
        *django_hooks((QuerySet,), ("resolve_expression",)).values(),
        *django_hooks(
            (Query,),
            (
                "resolve_expression",
                "resolve_lookup_value",
                "check_related_objects",
                "has_limit_one",
                "clear_ordering",
                "clear_select_clause",
                "add_fields",
            ),
        ).values(),
    )
)
_QUERY = original(QuerySet, "query", property)
_OPERAND = _core._OrmGuard(
    (
        *django_hooks((QuerySet,), ("__getattribute__", "__getattr__", "_query", "_db", "_deferred_filter")).values(),
        *django_hooks((Query,), ("bump_prefix", "change_aliases")).values(),
    )
)


def _members(classes, names):
    """Check inherited Django methods and descriptors without binding them."""
    for owner in {base for cls in classes for base in cls.__mro__[:-1]}:
        attrs = vars(owner)
        expected = {}
        for name in names:
            if name not in attrs:
                continue
            value = fn = attrs[name]
            if type(value) in (staticmethod, classmethod):
                fn = value.__func__
            elif type(value) is property:
                fn = value.fget
            elif type(value) is cached_property:
                fn = value.func
                yield constants(vars(value), func=fn)
            if (
                stock(name, fn)
                or (type(value) is bool and name in ("conditional", "contains_aggregate", "contains_over_clause"))
                or (value is None and name == "related_model")
                or (
                    owner is tree.Node
                    and type(fn) is FunctionType
                    and fn.__globals__ is vars(tree)
                    and fn.__qualname__ == f"Node.{name}"
                )
            ):
                expected[name] = value
        yield constants(owner, set(names).difference(expected), **expected)


_EXPRESSION_METHODS = (
    "__init__",
    "_parse_expressions",
    "conditional",
    "contains_aggregate",
    "contains_over_clause",
    "copy",
    "__getstate__",
    "resolve_expression",
    "relabeled_clone",
    "get_source_expressions",
    "set_source_expressions",
    "get_group_by_cols",
)
_REPLAY = _core._OrmGuard(
    (
        *_members(
            (QuerySet,),
            (
                "__setattr__",
                "all",
                "model",
                "_for_write",
                "_fields",
                "_known_related_objects",
                "_result_cache",
                "_sticky_filter",
                "_defer_next_filter",
                "_hints",
                "_fetch_mode",
                "_iterable_class",
                "_prefetch_related_lookups",
                "_cloning_enabled",
            ),
        ),
        *_members((Options,), ("get_field", "_forward_fields_map", "fields_map", "pk_fields", "concrete_fields")),
        *_members((class_or_instance_method,), ("__get__",)),
        *_members(
            (Query,),
            (
                "check_filterable",
                "demote_joins",
                "promote_joins",
                "clear_deferred_loading",
                "clear_select_fields",
                "set_extra_mask",
                "set_select",
                "add_select_related",
                "clear_limits",
                "base_table",
                "is_sliced",
                "_subquery_fields_len",
                "has_select_fields",
                "extra_select",
                "split_exclude",
                "add_filter",
                "trim_start",
                "relabeled_clone",
                "contains_aggregate",
                "contains_over_clause",
                "get_source_expressions",
            ),
        ),
        *_members(
            (WhereNode,),
            (
                "__init__",
                "add",
                "create",
                "_resolve_node",
                "relabel_aliases",
                "relabeled_clone",
                "resolve_expression",
                "contains_aggregate",
                "contains_over_clause",
                "_contains_aggregate",
                "_contains_over_clause",
                "__len__",
                "__bool__",
            ),
        ),
        *_members((Q,), ("_check_connector", "create", "resolve_expression")),
        *_members((JoinPromoter,), ("__init__", "add_votes", "update_join_types")),
        constants(MultiJoin, __init__=original(MultiJoin, "__init__")),
        *_members((BooleanField,), ("__init__",)),
        *_members(
            (*_orm_schema._KINDS, *_orm_schema._RELATIONS), ("__eq__", "db_type", "db_type_parameters", "rel_db_type")
        ),
        *_members(
            _orm_schema._RELATIONS,
            ("path_infos", "related_model", "related_fields", "reverse_related_fields", "foreign_related_fields"),
        ),
        *_members((expressions.Col,), ("__hash__", "field")),
        *_members((expressions.F,), ("__eq__",)),
        *_members((expressions.Case, expressions.When), ("output_field", "_output_field_or_none")),
        *_members(
            (
                expressions.Col,
                expressions.Value,
                expressions.F,
                expressions.CombinedExpression,
                expressions.When,
                expressions.Case,
            ),
            _EXPRESSION_METHODS,
        ),
    )
)
_AGGREGATES = _core._OrmGuard(
    tuple(
        _members(
            (*_orm_aggregates._AGGREGATES, expressions.Star, *_FILTER_NODES),
            (*_EXPRESSION_METHODS, "from_param"),
        )
    )
)
_JOINS = _core._OrmGuard(
    tuple(
        _members(
            (expressions.ResolvedOuterRef, expressions.Subquery, expressions.Exists),
            (*_EXPRESSION_METHODS, "get_lookup"),
        )
    )
)
_LOOKUPS = {
    cls: _core._OrmGuard(
        tuple(
            _members(
                (cls,),
                (
                    *_EXPRESSION_METHODS,
                    *(("output_field",) if issubclass(cls, Lookup) else ()),
                    "_output_field_or_none",
                    "get_prep_lookup",
                    "get_prep_lhs",
                    "rhs_is_direct_value",
                    "get_lookup",
                ),
            )
        )
    )
    for cls in _orm_schema._LOOKUP_CLASSES
}


def _accepts(state, model, lookups):
    """Validate the same tables, expression sources and lookup registrations as a direct read."""
    from . import _orm_native  # noqa: PLC0415

    if type(state) is not _orm_native._Pending:
        return False
    schema = state.schema
    joined = type(schema) is _orm_relations.RelatedSchema
    base = schema.base if joined else schema
    if (
        type(base) is not _orm_schema.Schema
        or base._model is not model
        or state.model is not model
        or type(state.plan) is not _core._OrmQuery
        or type(state.chained) is not bool
        or type(state.subqueries) is not tuple
        or (state.plan.has_aggregates and not _AGGREGATES.unchanged())
        or (joined and not _JOINS.unchanged())
    ):
        return False
    keys = state.plan.lookups()
    comparisons = state.plan.expression_lookups() if state.plan.has_annotations else ()
    if not schema.accepts(keys) or not _orm_expressions.unchanged(state.plan, comparisons):
        return False
    groups = schema._lookups(keys).items() if joined else ((base, keys),)
    for table, columns in groups:
        # A transform changes the field that constructs the next lookup.
        # schema.accepts() already checked the chain on this exact column.
        transformed = None
        for index, name in columns:
            lookups.add((transformed or table._fields[index][3])[name])
            transformed = _orm_schema.TRANSFORM_LOOKUPS.get(name)
    for floating, name in comparisons:
        registry = _orm_schema._INTEGER if floating is False else _orm_schema._PLAIN
        lookups.add(registry[name])
    if joined:
        # An excluded multi-valued join may synthesize an equality against
        # the parent key while Django splits the predicate into NOT EXISTS.
        for table in schema.tables:
            for link, _, _ in table._targets.values():
                if _orm_schema._registered(link, "exact") is not _orm_schema._RELATED["exact"]:
                    return False
        lookups.add(_orm_schema._RELATED["exact"])
    return True


def _pending_query(state, model):
    """Inspect immutable input plans without materializing a Query."""
    from . import _orm_eligibility, _orm_native  # noqa: PLC0415

    lookups = set()
    if (
        not _REPLAY.unchanged()
        or not _orm_native._active.unchanged()
        or not _orm_eligibility._QUERY_GUARDS[Query].unchanged()
        or not _orm_eligibility._ORDER_CONDITIONS.unchanged()
        or not _accepts(state, model, lookups)
    ):
        return None
    # filter_plan() records each embedded snapshot, including descendants.
    # Its own database alias stays attached for Django's cross-database check.
    for operand in state.subqueries:
        if type(operand) is not tuple or len(operand) != 3:
            return None
        child, alias, _ = operand
        if (
            type(alias) not in (str, NoneType)
            or type(child) is not _orm_native._Pending
            or not _accepts(child, child.model, lookups)
        ):
            return None
    for cls in lookups:
        if not _LOOKUPS[cls].unchanged() or not _orm_eligibility._ORDER_INPUT_GUARDS[cls].unchanged():
            return None
    return state


def scalar_operand(rows):
    """Validate a QuerySet operand for a late CASE or INSERT expression."""
    from . import _orm_native  # noqa: PLC0415

    if type(rows) is not QuerySet or not _GUARD.unchanged() or not _OPERAND.unchanged():
        return None
    getter = vars(QuerySet).get("query")
    if type(getter) is not property or (
        getter is not _QUERY and (getter is not _orm_native._resolve or _orm_native._query is not _QUERY)
    ):
        return None
    # Reading rows.query itself could apply a deferred filter or materialize
    # the original pending plan before Django resolves this expression.
    data = vars(rows)
    if (
        type(data) is not dict
        or "resolve_expression" in data
        or data.get("_deferred_filter", False) is not None
        or type(data.get("_db", False)) not in (str, NoneType)
    ):
        return None
    query = data.get("_query")
    if type(query) is _orm_native._Pending and getter is _orm_native._resolve:
        return _pending_query(query, data.get("model"))
    return query if type(query) is Query else None


def nested(operands):
    """Keep the plan and the database alias of each operand for the checks before a read."""
    from . import _orm_native  # noqa: PLC0415

    return tuple((_orm_native._Pending(*operand), alias, output) for *operand, alias, output in operands)


def annotations(state, kwargs):
    """Snapshot the subqueries that become columns. The other values stay the same."""
    if not any(map(_orm_correlated.contains_subquery, kwargs.values())):
        return state, kwargs
    scope = _orm_correlated.Scope.outer(state.schema)
    values = {}
    for name, value in kwargs.items():
        if _orm_correlated.contains_subquery(value) and (value := scope.column(value)) is None:
            return state, None
        values[name] = value
    if len(scope.operands) + len(state.subqueries) > 64:
        return state, None
    return state._replace(subqueries=state.subqueries + nested(scope.operands)), values


def _no_rows(rows):
    """Read a plain none() on the right side of IN. A combined query can still have rows."""
    from . import _orm_native, _orm_terminal  # noqa: PLC0415

    if (
        type(rows) is not QuerySet
        or type(rows._query) is not Query
        or not _orm_native.plain_read(rows, terminal="operand")
        or not _orm_terminal.empty(rows)
    ):
        return None
    schema = _orm_schema.schema_for(rows.model)
    # Django also renders no part of a query that selects one annotation.
    if rows._fields is not None and len(rows._fields) != 1:
        return None
    return _orm_native._Pending(rows.model, schema, schema.plan.none())


def _parts(state):
    """Find each operand of a set operation. The state itself has no lookups."""
    for part in state.sharing.parts if state.combinator else ():
        yield part
        yield from _parts(part)


def filter_plan(state, args, kwargs, negate, pending, joined=False):
    """Snapshot the inner query before any changes to the caller's QuerySet."""
    if not _GUARD.unchanged():
        return state, None
    operands = []
    scope = _orm_correlated.Scope.outer(state.schema)

    def replace(key, value):
        if key is None:
            return value if (operand := scope.snapshot(value)) is None else operand
        path, _, lookup = key.rpartition("__")
        if lookup not in _orm_correlated.OPERATORS:
            path, lookup = key, "exact"
        if type(value) is expressions.Subquery:
            return value if (operand := scope.snapshot(value, lookup=lookup)) is None else operand
        inner = pending(value) or (_no_rows(value) if lookup == "in" else None)
        if inner is None or (value._db is not None and type(value._db) is not str):
            return value
        if value._fields is not None and type(value._fields) is not tuple:
            return value
        if not value._fields:
            # The implicit projection is the primary key. Django validates
            # relation targets and can select another field for a to_field FK.
            target = _orm_relations._instance_target(state.schema, path)
            base = inner.schema.base if type(inner.schema) is _orm_relations.RelatedSchema else inner.schema
            if target is not None and target is not base._pk:
                return value
        snapshot = QuerySet(inner.model, inner, value._db) if type(value._query) is not Query else value._chain()
        if (operand := inner.plan.as_subquery(Q, snapshot, lookup)) is None:
            return value
        operands.extend(inner.subqueries)
        operands.append((inner, value._db, None))
        if inner.combinator:
            operands.extend((part, value._db, None) for part in _parts(inner))
        return operand

    mapped = _orm_expressions.map_filter(args, kwargs, replace)
    if mapped is not None and scope.missing:
        # An outer reference can name a column of a relation without a join.
        from . import _orm_native  # noqa: PLC0415

        related = _orm_relations.for_fields(state.schema, scope.missing)
        if joined or (extended := _orm_native._expand(state, related)) is None:
            return state, None
        return filter_plan(extended, args, kwargs, negate, pending, True)
    operands.extend(nested(scope.operands))
    if mapped is None or not operands or len(operands) + len(state.subqueries) > 64:
        return state, None
    if (plan := state.plan.filter(Q, *mapped, negate)) is None:
        return state, None
    return state._replace(subqueries=state.subqueries + tuple(operands)), plan


def lookups(operands, wrapper=None):
    """Recheck each model's own lookup registry and database at execution."""
    if operands and not (_GUARD.unchanged() and _orm_correlated.standard()):
        return None
    checks = []
    for inner, alias, output in operands:
        if wrapper is not None and alias is not None and alias != wrapper.alias:
            return None
        # A column of an annotation uses the lookups of its own field.
        if output is not None and not _orm_correlated.stock_result(output):
            return None
        if inner.combinator and wrapper is not None and not _orm_postgres.supports_combinations(wrapper):
            return None
        keys = inner.plan.lookups()
        if not inner.schema.accepts(keys):
            return None
        checks.extend(keys)
        # An outer reference in a text test uses the pattern operators of the backend.
        if (
            wrapper is not None
            and any(name in _orm_resolved_lookups._PATTERNS for _, name in keys)
            and not _orm_resolved_lookups.ordinary(wrapper)
        ):
            return None
        if inner.plan.has_annotations:
            tests = inner.plan.expression_lookups()
            if not (
                _orm_expressions.unchanged(inner.plan, tests)
                if wrapper is None
                else _orm_expressions.backend_ok(inner.plan, wrapper, tests)
            ):
                return None
            checks.extend((0, name) for _, name in tests)
            if wrapper is not None and (needs := inner.plan.needs):
                if (zone := _orm_temporal.zone_lookups(needs, wrapper.ops)) is None:
                    return None
                checks.extend(zone)
    return tuple(checks)
