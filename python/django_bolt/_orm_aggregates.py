"""Cache Django's SELECT for resolved, parameter-free aggregate columns."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.core.exceptions import EmptyResultSet, FullResultSet
from django.db.models import Avg, Count, F, ForeignKey, Max, Min, OneToOneField, Sum
from django.db.models.expressions import Col, Star

from ._orm_compiler import SelectCache, SQLCompiler, _shape, _standard, _with_predicate

_AGGREGATES = (Avg, Count, Max, Min, Sum)
_AGGREGATE_ATTRS = frozenset(
    ("_constructor_args", "distinct", "filter", "default", "order_by", "source_expressions", "extra")
)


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
            or len(expression.source_expressions) != 1
            or type(expression.distinct) is not bool
            or any(name in vars(expression) for name in ("function", "template", "as_sql", "as_postgresql"))
        ):
            return None
        source = expression.source_expressions[0]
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
    if annotations is None or (shape := _shape(query, skip_annotations=True)) is None:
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
        or (shape := _shape(query)) is None
    ):
        return None
    fields = query.model._meta._forward_fields_map
    columns = []
    for alias, expr in (*((None, arg) for arg in args), *kwargs.items()):
        if type(expr) not in _AGGREGATES or (alias is not None and type(alias) is not str):
            return None
        positional, options = expr._constructor_args
        if (
            len(positional) != 1
            or type(positional[0]) is not str
            or options.keys() - {"distinct"}
            or type(expr.distinct) is not bool
            or expr.extra
            or expr.filter is not None
            or expr.default is not None
            or getattr(expr, "order_by", None) is not None
            or not vars(expr).keys() <= _AGGREGATE_ATTRS
            or len(expr.source_expressions) != 1
        ):
            return None
        name = positional[0]
        source = expr.source_expressions[0]
        if name == "*":
            if type(source) is not Star or vars(source).keys() - {"_constructor_args"}:
                return None
        else:
            if type(source) is not F or source.name != name or vars(source).keys() - {"_constructor_args", "name"}:
                return None
            field = query.model._meta.pk if name == "pk" else fields.get(name)
            if field is None or field.is_relation or not field.concrete:
                return None
        columns.append((alias, type(expr), name, expr.distinct))

    try:
        predicate = compiler.compile(query.where) if query.where else ("", ())
    except (EmptyResultSet, FullResultSet):
        return None
    key = "summary", shape, tuple(columns), predicate[0]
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
