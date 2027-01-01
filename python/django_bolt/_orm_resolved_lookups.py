"""Django lookup classes and PostgreSQL operations implemented by the resolved renderer."""

from __future__ import annotations

from functools import lru_cache

import django
from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db.models import Exists, Q, lookups
from django.db.models.expressions import ColPairs
from django.db.models.fields import related_lookups as related
from django.db.models.fields import tuple_lookups as tuples
from django.db.models.sql.query import Query

from . import _core, _orm_postgres, _orm_resolved_json
from ._orm_hooks import _native, check_cached, class_hooks, constants, django_hooks

_COMPARISONS = {
    "exact": (lookups.Exact, lookups.IntegerFieldExact, related.RelatedExact, lookups.YearExact),
    "gt": (lookups.GreaterThan, lookups.IntegerGreaterThan, related.RelatedGreaterThan, lookups.YearGt),
    "gte": (
        lookups.GreaterThanOrEqual,
        lookups.IntegerGreaterThanOrEqual,
        related.RelatedGreaterThanOrEqual,
        lookups.YearGte,
    ),
    "lt": (lookups.LessThan, lookups.IntegerLessThan, related.RelatedLessThan, lookups.YearLt),
    "lte": (lookups.LessThanOrEqual, lookups.IntegerLessThanOrEqual, related.RelatedLessThanOrEqual, lookups.YearLte),
    "in": (lookups.In, related.RelatedIn),
    "range": (lookups.Range,),
    "isnull": (lookups.IsNull, related.RelatedIsNull),
    "iexact": (lookups.IExact, lookups.UUIDIExact),
    "contains": (lookups.Contains, lookups.UUIDContains),
    "icontains": (lookups.IContains, lookups.UUIDIContains),
    "startswith": (lookups.StartsWith, lookups.UUIDStartsWith),
    "istartswith": (lookups.IStartsWith, lookups.UUIDIStartsWith),
    "endswith": (lookups.EndsWith, lookups.UUIDEndsWith),
    "iendswith": (lookups.IEndsWith, lookups.UUIDIEndsWith),
    "regex": (lookups.Regex,),
    "iregex": (lookups.IRegex,),
}
_TUPLES = {
    "exact": tuples.TupleExact,
    "gt": tuples.TupleGreaterThan,
    "gte": tuples.TupleGreaterThanOrEqual,
    "lt": tuples.TupleLessThan,
    "lte": tuples.TupleLessThanOrEqual,
    "isnull": tuples.TupleIsNull,
    "in": tuples.TupleIn,
}
for _name, _cls in _TUPLES.items():
    _COMPARISONS[_name] += (_cls,)
LOOKUPS = tuple(cls for group in _COMPARISONS.values() for cls in group)
_LOOKUP_METHODS = (
    "__getattribute__",
    "as_sql",
    "as_postgresql",
    "get_db_prep_lookup",
    "process_lhs",
    "process_rhs",
    "get_rhs_op",
    "rhs_is_direct_value",
    "batch_process_rhs",
    "resolve_expression_parameter",
    "get_direct_rhs_sql",
    "get_fallback_sql",
    "get_bound_params",
    "year_lookup_bounds",
    "is_simple_lookup",
)
_BACKEND_METHODS = (
    "adapt_json_value",
    "year_lookup_bounds_for_date_field",
    "year_lookup_bounds_for_datetime_field",
    "date_trunc_sql",
    "datetime_trunc_sql",
    "time_trunc_sql",
    "subtract_temporals",
    "binary_placeholder_sql",
    "window_frame_rows_start_end",
    "window_frame_range_start_end",
    "window_frame_value",
    "prepare_join_on_clause",
    "for_update_sql",
    "explain_query_prefix",
)
_OP_OVERRIDES = frozenset(_BACKEND_METHODS)
_OPERATORS = _orm_postgres._OPERATORS | {"regex": "~ %s", "iregex": "~* %s"}
_PATTERNS = {
    "contains": "LIKE '%%' || {} || '%%'",
    "icontains": "LIKE '%%' || UPPER({}) || '%%'",
    "startswith": "LIKE {} || '%%'",
    "istartswith": "LIKE UPPER({}) || '%%'",
    "endswith": "LIKE '%%' || {}",
    "iendswith": "LIKE '%%' || UPPER({})",
}
_ESCAPE = r"REPLACE(REPLACE(REPLACE({}, E'\\', E'\\\\'), E'%%', E'\\%%'), E'_', E'\\_')"


def _lookup_guard(name, cls):
    methods = _LOOKUP_METHODS
    defaults = {"lookup_name": name}
    if issubclass(cls, related.RelatedLookupMixin):
        methods += ("__setattr__", "rhs")
    if issubclass(cls, lookups.FieldGetDbPrepValueMixin):
        defaults["get_db_prep_lookup_value_is_iterable"] = name in ("in", "range")
    if issubclass(cls, lookups.IntegerFieldOverflow):
        defaults["underflow_exception"] = FullResultSet if name in ("gt", "gte") else EmptyResultSet
        defaults["overflow_exception"] = FullResultSet if name in ("lt", "lte") else EmptyResultSet
    else:
        methods += ("underflow_exception",)
    if cls is lookups.PostgresOperatorLookup:
        defaults["postgres_operator"] = None
    elif cls in _orm_resolved_json.OPERATORS:
        defaults["postgres_operator"] = _orm_resolved_json.OPERATORS[cls]
    elif name in _PATTERNS:
        defaults["param_pattern"] = {"startswith": "%s%%", "endswith": "%%%s"}.get(name.removeprefix("i"), "%%%s%%")
    checks = class_hooks(cls, methods, **defaults)
    return None if checks is None else _core._OrmGuard(checks)


# Resolve by exact class in Rust. An unused lookup registration should not
# add checks to ordinary reads or invalidate queries on unrelated fields.
LOOKUP_GUARDS = {cls: _lookup_guard(name, cls) for name, group in _COMPARISONS.items() for cls in group}
LOOKUP_GUARDS[lookups.PostgresOperatorLookup] = _lookup_guard(None, lookups.PostgresOperatorLookup)
LOOKUP_GUARDS.update(
    (cls, _lookup_guard(name, cls)) for name, group in _orm_resolved_json.LOOKUPS.items() for cls in group
)


@lru_cache(maxsize=1)
def _backend(wrapper, operations):
    checks = list(django_hooks((operations,), _BACKEND_METHODS).values())
    if "operators" not in vars(wrapper):
        # integer_adapters() already rejected PostGIS operator overrides.
        wrapper = wrapper.__base__
    attrs = vars(wrapper)
    escape = attrs.get("pattern_esc")
    if type(escape) is not str or escape != _ESCAPE:
        return None
    checks.append(constants(wrapper, pattern_esc=escape))
    for name, expected in (("operators", _OPERATORS), ("pattern_ops", _PATTERNS)):
        table = attrs.get(name)
        if type(table) is not dict or any(type(table.get(k)) is not str or table[k] != v for k, v in expected.items()):
            return None
        checks.append(constants(wrapper, **{name: table}))
        checks.append(constants(table, **{k: table[k] for k in expected}))
    return _core._OrmGuard(checks)


def ordinary(connection, *, worker_in=False, read=True):
    """Validate the active operator tables and parameter adapters without calling lookup hooks."""
    if _orm_postgres.integer_adapters(connection, (), worker_in=worker_in, read=read) is None:
        return False
    wrapper = vars(connection)
    ops = wrapper["ops"]
    return (
        check_cached(_backend, type(connection), type(ops))
        and "pattern_ops" not in wrapper
        and "pattern_esc" not in wrapper
        and _OP_OVERRIDES.isdisjoint(vars(ops))
    )


SCALAR_LOOKUPS = {name: _COMPARISONS[name][0] for name in ("exact", "gt", "gte", "lt", "lte")}
_TUPLE_FLAGS = {"supports_tuple_lookups": True}
if django.VERSION >= (6, 0):
    _TUPLE_FLAGS["supports_tuple_comparison_against_subquery"] = True


@lru_cache(maxsize=1)
def _tuple_guard(features):
    flags = class_hooks(features, (), **_TUPLE_FLAGS)
    registry = vars(related).get("tuple_lookups")
    if flags is None or type(registry) is not dict:
        return None
    return _core._OrmGuard(
        (
            *flags,
            *django_hooks((ColPairs, tuples.Tuple), ("get_cols", "as_sql", "as_postgresql", "__iter__")).values(),
            constants(
                vars(related),
                tuple_lookups=registry,
                TupleIn=tuples.TupleIn,
                get_normalized_value=_native(vars(related).get("get_normalized_value")),
            ),
            constants(registry, **_TUPLES),
        )
    )


_SCALAR_GUARD = _core._OrmGuard(
    (
        *django_hooks(tuple(SCALAR_LOOKUPS.values()), ("__init__", "get_prep_lookup", "get_prep_lhs")).values(),
        *django_hooks((Exists,), ("__init__", "resolve_expression", "as_sql", "as_postgresql")).values(),
        *django_hooks((Query,), ("add_q", "_add_q", "exists", "build_filter", "clear_ordering")).values(),
        constants(vars(Q), __init__=_native(vars(Q).get("__init__"))),
    )
)


def tuple_columns(node, features):
    """Return the ordered fields for a tuple comparison or multi-column relation."""
    if not check_cached(_tuple_guard, type(features)):
        return None
    if any(type(vars(features).get(name, True)) is not bool for name in _TUPLE_FLAGS):
        return None
    if not features.supports_tuple_lookups and not _SCALAR_GUARD.unchanged():
        return None
    cls = _TUPLES.get(node.lookup_name)
    relation = isinstance(node, (related.RelatedLookupMixin, related.RelatedIn))
    if cls is None or (not relation and type(node) is not cls):
        return None
    # Related lookups normally delegate to the corresponding tuple lookup.
    if relation and ((check := LOOKUP_GUARDS[cls]) is None or not check.unchanged()):
        return None
    lhs = node.lhs
    if type(lhs) is ColPairs:
        keys = None
        if relation:
            from ._orm_relations import loaded_tuple_keys  # noqa: PLC0415

            keys = loaded_tuple_keys(lhs, node.rhs, many=type(node) is related.RelatedIn)
        return lhs.get_cols(), relation, keys
    if not relation and type(lhs) is tuples.Tuple and not lhs.extra:
        return lhs.source_expressions, False, None
    return None
