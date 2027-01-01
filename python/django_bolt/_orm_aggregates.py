"""Validate local aggregate columns and cache Django's compiled SELECT statements."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from functools import lru_cache
from itertools import chain
from typing import Any

import django
from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db import models
from django.db.backends.postgresql.compiler import SQLAggregateCompiler
from django.db.models import (
    Aggregate,
    Avg,
    Count,
    DecimalField,
    F,
    FloatField,
    ForeignKey,
    Func,
    IntegerField,
    Max,
    Min,
    OneToOneField,
    StdDev,
    Sum,
    Variance,
    aggregates,
)
from django.db.models.expressions import BaseExpression, Col, Star
from django.db.models.sql import query as sql_query
from django.db.models.sql import subqueries
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import AggregateQuery
from django.utils.functional import cached_property

from . import _core
from ._orm_compiler import SelectCache, SQLCompiler, _shape, _standard, _with_predicate
from ._orm_eligibility import _COLUMN_CONSTRUCTION, _FIELD_HOOKS, _constructor
from ._orm_hooks import constants, django_hooks, original, stock
from ._orm_schema import _FILTER_CHECKS, _KINDS, _native_fields, _options, _ordinary

_FUNCTIONS = {Avg: "AVG", Count: "COUNT", Max: "MAX", Min: "MIN", Sum: "SUM"}
_AGGREGATES = tuple(_FUNCTIONS)
# The constructor selects one of these functions for each instance.
_SPREADS = {StdDev: ("STDDEV_POP", "STDDEV_SAMP"), Variance: ("VAR_POP", "VAR_SAMP")}
_AGGREGATE_ATTRS = frozenset(("_constructor_args", "distinct", "filter", "default", "source_expressions", "extra"))
if django.VERSION >= (6, 0):
    _AGGREGATE_ATTRS |= {"order_by"}

_MISSING = object()
_POSITIONAL = object()
_COUNT_OUTPUT = vars(Count).get("output_field")
_STATIC = _AGGREGATE_ATTRS | frozenset(
    (
        "function",
        "name",
        "template",
        "output_field",
        "_output_field_or_none",
        "contains_aggregate",
        "convert_value",
        "_convert_value_noop",
        "default_alias",
        "empty_result_set_value",
    )
)


def _text(owner, name, expected):
    value = vars(owner).get(name)
    return value if type(value) is str and value == expected else _MISSING


def _static_method(owner, name):
    value = vars(owner).get(name)
    if type(value) is staticmethod and stock(name, value.__func__):
        return value
    return _MISSING


def _expression_checks():
    """Django resolution and conversion hooks shared by scalars and aggregates."""
    checks = list(django_hooks((Query,), ("check_alias", "resolve_ref")).values())
    checks.append(
        constants(
            models.QuerySet,
            _validate_values_are_expressions=_static_method(models.QuerySet, "_validate_values_are_expressions"),
        )
    )
    checks.extend(
        django_hooks(
            (IntegerField, FloatField, DecimalField),
            (
                "__getattribute__",
                "__init__",
                "__new__",
                "get_internal_type",
                "get_db_converters",
                "from_db_value",
                "select_format",
            ),
        ).values()
    )
    owner = BaseExpression
    attrs = vars(owner)
    expected = {}
    expected["empty_result_set_value"] = NotImplemented
    expected["_output_field_or_none"] = original(owner, "_output_field_or_none", property)
    expected["_convert_value_noop"] = _static_method(owner, "_convert_value_noop")
    for name in ("output_field", "convert_value", "contains_aggregate"):
        value = attrs.get(name)
        if type(value) is cached_property and stock(name, value.func):
            expected[name] = value
            checks.append(constants(vars(value), func=value.func))
        else:
            expected[name] = _MISSING
    checks.append(constants(owner, _STATIC.difference(expected), **expected))
    return checks


def _summary_checks(aggregates=(*_AGGREGATES, *_SPREADS)):
    """Inspect live class dictionaries, including inherited SQL and conversion hooks."""
    methods = django_hooks(
        (*aggregates, F, Star, Col),
        (
            "__getattribute__",
            "__getattr__",
            "__setattr__",
            "__copy__",
            "__getstate__",
            "__setstate__",
            "as_sql",
            "as_postgresql",
            "resolve_expression",
            "_resolve_output_field",
            "get_source_fields",
            "get_source_expressions",
            "set_source_expressions",
            "get_group_by_cols",
            "get_db_converters",
            "select_format",
            "copy",
            "get_refs",
            "replace_expressions",
        ),
    )
    checks = list(methods.values())
    checks.extend(django_hooks((Query,), ("get_aggregation",)).values())
    for owner in methods:
        expected = {}
        if owner in _FUNCTIONS:
            expected["function"] = _text(owner, "function", _FUNCTIONS[owner])
            expected["name"] = _text(owner, "name", owner.__name__)
            if owner is Count:
                expected.update(output_field=_COUNT_OUTPUT, empty_result_set_value=0)
        elif owner in _SPREADS:
            expected["name"] = _text(owner, "name", owner.__name__)
        elif owner is Aggregate:
            template = "%(function)s(%(distinct)s%(expressions)s)"
            if django.VERSION >= (6, 0):
                template = "%(function)s(%(distinct)s%(expressions)s%(order_by)s)%(filter)s"
            expected.update(
                template=_text(owner, "template", template),
                name=None,
                default_alias=original(owner, "default_alias", property),
                empty_result_set_value=None,
                contains_aggregate=True,
            )
        elif owner is Func:
            expected.update(function=None, template=_text(owner, "template", "%(function)s(%(expressions)s)"))
        elif owner is BaseExpression:
            continue
        checks.append(constants(owner, _STATIC.difference(expected), **expected))
    return tuple(checks)


_AGGREGATE_CHECKS = _summary_checks()
# Query.get_aggregation() wraps slices, DISTINCT and grouped results in an
# AggregateQuery. A hook on the outer query can change the inner predicates.
_OUTER_CHECKS = (
    constants(vars(subqueries), AggregateQuery=AggregateQuery),
    constants(AggregateQuery, ("annotation_select", "inner_query"), compiler="SQLAggregateCompiler"),
    constants(Query, annotation_select=original(Query, "annotation_select", property)),
    constants(SQLAggregateCompiler, ("execute_sql",)),
    *django_hooks(
        (AggregateQuery,),
        ("__new__", "__init__", "__getattribute__", "__setattr__", "clear_ordering", "clear_limits", "get_compiler"),
    ).values(),
    *django_hooks(
        (SQLAggregateCompiler,),
        ("__init__", "as_sql", "compile", "apply_converters", "get_converters", "has_composite_fields"),
    ).values(),
)
standard_aggregation = _core._OrmGuard(_OUTER_CHECKS).unchanged
_SUMMARY_HOOKS = _core._OrmGuard((*_expression_checks(), *_AGGREGATE_CHECKS, *_OUTER_CHECKS))
_COUNT_HOOKS = _core._OrmGuard(
    (
        *_expression_checks(),
        *_summary_checks((Count,)),
        *_OUTER_CHECKS,
        *_COLUMN_CONSTRUCTION,
        constants(Func, ("__reduce__", "__reduce_ex__"), __new__=_constructor(Func)),
        *(constants(owner, ("__new__", "__reduce__", "__reduce_ex__")) for owner in (Count, Aggregate, Star)),
        constants(Count, arity=1, allows_composite_expressions=True),
        *django_hooks((Count, Star), ("__init__", "_parse_expressions")).values(),
        constants(vars(sql_query), Count=Count),
        constants(vars(aggregates), Star=Star),
    )
)


def standard_count():
    """Query.get_count() constructs a Count('*') with the live Django class."""
    return (
        _COUNT_HOOKS.unchanged()
        and type(_COUNT_OUTPUT) is IntegerField
        and _FIELD_HOOKS.isdisjoint(vars(_COUNT_OUTPUT))
    )


_COUNT_CONVERTERS = _core._OrmGuard(
    (
        *_expression_checks(),
        *django_hooks((Count,), ("get_db_converters", "__getattribute__", "__getattr__")).values(),
        constants(Count, ("convert_value", "_convert_value_noop"), output_field=_COUNT_OUTPUT),
        *(
            constants(owner, ("convert_value", "_convert_value_noop", "output_field"))
            for owner in Count.__mro__[1:-1]
            if owner is not BaseExpression
        ),
    )
)
_CONVERTER_ATTRS = frozenset(("get_db_converters", "get_internal_type", "from_db_value"))


@lru_cache(maxsize=1)
def count_state(operations):
    """Keep only the value state of the guarded, model-free COUNT(*) expression."""
    count = Count("*").resolve_expression(summarize=True)
    (star,) = vars(count).pop("source_expressions")
    guard = _core._OrmGuard(tuple(django_hooks((operations,), ("get_db_converters", "__getattribute__")).values()))
    return operations, guard, (vars(count), vars(star))


def count_result(state, rows, wrapper):
    if not rows:
        return 0
    value = rows[0][0]
    operations, guard, template = state
    if (
        _COUNT_CONVERTERS.unchanged()
        and type(_COUNT_OUTPUT) is IntegerField
        and _CONVERTER_ATTRS.isdisjoint(vars(_COUNT_OUTPUT))
        and type(wrapper.ops) is operations
        and "get_db_converters" not in vars(wrapper.ops)
        and guard.unchanged()
    ):
        return value
    # A replacement installed during I/O must see a private expression.
    # Avoid calling a new constructor, resolver, or copy hook after dispatch.
    attrs, source = deepcopy(template)
    star = object.__new__(Star)
    object.__getattribute__(star, "__dict__").update(source)
    count = object.__new__(Count)
    object.__getattribute__(count, "__dict__").update(attrs, source_expressions=[star])
    converters = wrapper.ops.get_db_converters(count) + count.get_db_converters(wrapper)
    for converter in converters:
        value = converter(value, count, wrapper)
    return value


def _attributes(expr):
    """Snapshot the dictionary. A custom key can run application code during a lookup."""
    data = vars(expr)
    if type(data) is not dict:
        return None
    data = data.copy()
    for key in data:
        if type(key) is not str:
            return None
    return data


def _summary_source(expr) -> tuple[str, bool] | None:
    """Accept only one bare field name or Count('*'). Never resolve an expression here."""
    data = _attributes(expr)
    if data is None or data.keys() != _AGGREGATE_ATTRS:
        return None
    constructor = data["_constructor_args"]
    distinct = data["distinct"]
    sources = data["source_expressions"]
    if (
        type(constructor) is not tuple
        or len(constructor) != 2
        or type(args := constructor[0]) is not tuple
        or len(args) != 1
        or type(name := args[0]) is not str
        or type(options := constructor[1]) is not dict
        or type(distinct) is not bool
        or (distinct and type(expr) not in (Count, Avg, Sum))
        or type(data["extra"]) is not dict
        or data["extra"]
        or data["filter"] is not None
        or data["default"] is not None
        or data.get("order_by") is not None
        or type(sources) is not list
    ):
        return None
    options = options.copy()
    if options and (len(options) != 1 or type(key := next(iter(options))) is not str or key != "distinct"):
        return None
    if options.get("distinct", False) is not distinct:
        return None
    sources = tuple(sources)
    if len(sources) != 1:
        return None
    source = sources[0]
    if name == "*":
        if type(expr) is not Count or distinct or type(source) is not Star:
            return None
    elif type(source) is not F or not name.isidentifier() or "__" in name:
        return None
    data = _attributes(source)
    if data is None:
        return None
    nested = data.get("_constructor_args")
    if (
        type(nested) is not tuple
        or len(nested) != 2
        or type(nested[0]) is not tuple
        or type(nested[1]) is not dict
        or nested[1]
    ):
        return None
    if name == "*":
        if len(data) != 1 or nested[0]:
            return None
    elif len(data) != 2 or data.get("name") is not name or len(nested[0]) != 1 or nested[0][0] is not name:
        return None
    return name, distinct


def _summary_field(model, opts, name):
    if name == "pk":
        field = opts["pk"]
    elif (fields := opts.get("_forward_fields_map", _MISSING)) is not _MISSING:
        if type(fields) is not dict:
            return False
        field = fields.get(name)
    else:
        # Django can build the field map lazily. Don't trigger that property.
        for field in _native_fields(opts["local_fields"]):
            cls = type(field)
            if cls is not models.AutoField and (type(cls) is not type or cls not in _FILTER_CHECKS):
                return False
            candidate = object.__getattribute__(field, "__dict__").get("name")
            if type(candidate) is str and candidate == name:
                break
        else:
            return False
    cls = type(field)
    return (
        (cls is models.AutoField or type(cls) is type)
        and cls in _KINDS
        and _FILTER_CHECKS[cls].unchanged()
        and _ordinary(field, cls, opts["db_table"], model)
        and vars(field).get("is_relation") is False
    )


def native_summary(model, args: tuple, kwargs: dict) -> tuple[tuple[str, str, str, bool], ...] | None:
    """Use Django's alias order without evaluating default_alias or resolving F objects."""
    if (
        type(args) is not tuple
        or type(kwargs) is not dict
        or not (args or kwargs)
        or not _SUMMARY_HOOKS.unchanged()
        or type(_COUNT_OUTPUT) is not IntegerField
        or not _FIELD_HOOKS.isdisjoint(vars(_COUNT_OUTPUT))
        or (opts := _options(model)) is None
    ):
        return None
    columns = {}
    for alias, expr in chain(kwargs.copy().items(), ((_POSITIONAL, arg) for arg in args)):
        cls = type(expr)
        if type(cls) is not type or cls not in _FUNCTIONS or (source := _summary_source(expr)) is None:
            return None
        name, distinct = source
        function = _FUNCTIONS[cls]
        if alias is _POSITIONAL:
            if name == "*":
                return None
            alias = f"{name}__{function.lower()}"
        elif type(alias) is not str or not alias.isidentifier():
            return None
        # Django resolves a reference to an earlier alias before a model field.
        if name in columns or (name != "*" and not _summary_field(model, opts, name)):
            return None
        columns[alias] = alias, function, name, distinct
    return tuple(columns.values())


def _column(col: Col) -> tuple | None:
    if (
        type(col) is not Col
        or (
            type(col.target).__module__ != "django.db.models.fields"
            and type(col.target) not in (ForeignKey, OneToOneField)
        )
        or not hasattr(col.target, "model")
        or "as_sql" in vars(col)
        or "as_postgresql" in vars(col)
    ):
        return None
    return col.alias, col.target.model, col.target.column


def _annotations(query: Any) -> tuple | None:
    """Only the WHERE clause may supply parameters. Django resolves all fields first."""
    if query.select_related or len(query.annotation_select) != len(query.annotations):
        return None
    columns = []
    for alias, expression in query.annotations.items():
        if (
            type(expression) not in _AGGREGATES
            or expression.filter is not None
            or expression.default is not None
            or getattr(expression, "order_by", None) is not None
            or expression.extra
            or type(sources := expression.source_expressions) is not list
            or type(expression.distinct) is not bool
            or any(name in vars(expression) for name in ("function", "template", "as_sql", "as_postgresql"))
        ):
            return None
        sources = tuple(sources)
        if len(sources) != 1:
            return None
        source = sources[0]
        if type(source) is Star:
            column = "*"
        elif (column := _column(source)) is None:
            return None
        if type(expression.output_field).__module__ != "django.db.models.fields":
            return None
        columns.append((alias, type(expression), expression.distinct, column))

    # values().annotate() can change both the projection and GROUP BY order.
    selected = None
    if query.selected is not None:
        selected = tuple(query.selected.items())
        if any(type(value) not in (int, str) for _, value in selected):
            return None
    projection = tuple(_column(col) for col in query.select)
    group = query.group_by
    if group is not None and group is not True:
        group = tuple(_column(col) for col in group)
        if None in group:
            return None
    if None in projection:
        return None
    # Explicit ordering and Meta.ordering differ for grouped queries.
    return tuple(columns), query.default_cols, selected, projection, group, bool(query.order_by)


def compile_annotations(cache: SelectCache, compiler: SQLCompiler) -> tuple[str, Any]:
    """Reuse SQL and column positions, keeping the current aggregate expressions for converters."""
    query = compiler.query
    annotations = _annotations(query)
    if annotations is None or (shape := _shape(compiler, skip_annotations=True)) is None:
        return compiler.as_sql()
    try:
        predicate = compiler.compile(query.where) if query.where else ("", ())
    except FullResultSet:
        return compiler.as_sql()
    key = "aggregate", shape, annotations, predicate[0]
    entry = cache.entries.get(key)
    if entry is not None:
        cache.entries.move_to_end(key)
        sql, columns, compiler.klass_info, compiler.annotation_col_map = entry
        compiler.select = [
            (query.annotations[alias] if col is None else col, rendered, alias) for col, rendered, alias in columns
        ]
        compiler.col_count = len(columns)
        compiler.has_extra_select = False
        return sql, tuple(predicate[1])

    aliases = len(query.alias_map)
    sql, params = _with_predicate(compiler, predicate)
    if (
        len(sql) <= 4096
        and not compiler.has_extra_select
        and len(query.alias_map) == max(aliases, 1)
        and len(params) == len(predicate[1])
        and all(
            not bound and (type(col) is Col or query.annotations.get(alias) is col)
            for col, (_, bound), alias in compiler.select
        )
    ):
        # An expression's constructor arguments can reference application objects.
        # Keep only its position and the rendered SQL.
        columns = [(col if type(col) is Col else None, rendered, alias) for col, rendered, alias in compiler.select]
        cache._put(key, (sql, columns, compiler.klass_info, compiler.annotation_col_map))
    return sql, params


def compile_summary(
    cache: SelectCache, compiler: SQLCompiler, args: tuple, kwargs: dict, build: Callable[[], SQLCompiler]
) -> tuple | None:
    """Skip aggregate resolution for a repeat of an ordinary aggregate over local fields.

    Only pristine built-in expressions constructed from one field name and
    optional distinct=True qualify. Django validates and resolves aliases on
    a miss. It also handles expression inputs and explicit output fields.
    """
    query = compiler.query
    if (
        not (args or kwargs)
        or query.is_sliced
        or not query.default_cols
        or query.select_related
        or len(query.alias_map) > 1
        or not _standard(compiler)
        or (shape := _shape(compiler)) is None
    ):
        return None
    columns = native_summary(query.model, args, kwargs)
    if columns is None:
        return None

    try:
        predicate = compiler.compile(query.where) if query.where else ("", ())
    except (EmptyResultSet, FullResultSet):
        return None
    key = "summary", shape, columns, predicate[0]
    entry = cache.entries.get(key)
    if entry is not None:
        cache.entries.move_to_end(key)
        sql, annotations = entry
        return sql, tuple(predicate[1]), annotations

    resolved = build()
    sql, params = _with_predicate(resolved, predicate)
    annotations = resolved.query.annotation_select
    if (
        len(sql) <= 4096
        and not resolved.has_extra_select
        and len(resolved.query.alias_map) == 1
        and len(params) == len(predicate[1])
        and all(not bound for _, (_, bound), _ in resolved.select)
    ):
        cache._put(key, (sql, annotations))
    return sql, params, annotations
