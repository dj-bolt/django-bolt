"""Bounded reuse of Django's compiled SELECTs on a worker."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from django.core.exceptions import FieldDoesNotExist, FullResultSet
from django.db.backends.postgresql.compiler import SQLCompiler
from django.db.models import ForeignKey, OneToOneField
from django.db.models.expressions import Col
from django.db.models.fields.reverse_related import ManyToOneRel, OneToOneRel
from django.db.models.query_utils import select_related_descend
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.where import WhereNode

from . import _orm_postgres, _orm_relations
from ._orm_eligibility import _FIELD_HOOKS, _SQL, _SQL_HOOKS

_LIMIT = 128
_AS_SQL = SQLCompiler.as_sql


def _columns(opts: Any) -> tuple | None:
    """Only built-in fields can supply reusable SELECT and join columns."""
    if opts.parents or opts.proxy or opts.order_with_respect_to:
        return None
    fields = opts.concrete_fields
    for field in fields:
        if type(field).__module__ == "django.db.models.fields":
            continue
        if (
            type(field) not in (ForeignKey, OneToOneField)
            or type(field.target_field).__module__ != "django.db.models.fields"
        ):
            return None
    return tuple(field.column for field in fields)


def _relation(field: Any, join: Join | None = None) -> tuple | None:
    """Exclude custom joins, including custom FK restrictions in reverse."""
    rel = field.field if type(field) in (ManyToOneRel, OneToOneRel) else field
    if type(rel) not in (ForeignKey, OneToOneField):
        return None
    if join is not None:
        # Django builds ON from join_fields. The column names captured by
        # Join.__init__ can stay unchanged when a Query replaces the fields.
        lhs, rhs = (rel, rel.target_field) if field is rel else (rel.target_field, rel)
        if not _orm_relations.single_pair(join.join_fields, lhs, rhs):
            return None
    target = field.related_model
    columns = _columns(target._meta)
    if columns is None:
        return None
    # A live field override can change a PostgreSQL cast or add an ON restriction.
    if (
        not _FIELD_HOOKS.isdisjoint(vars(rel))
        or not _FIELD_HOOKS.isdisjoint(vars(rel.target_field))
        or (field is not rel and ("get_extra_restriction" in vars(field) or "get_joining_fields" in vars(field)))
    ):
        return None
    return field, target, target._meta.db_table, columns, rel.null, rel.column, rel.target_field.column


def _joins(query: Query) -> tuple | None:
    # Preserve order and inactive aliases. Django can reuse an inactive
    # alias when resolving ordering or select_related during compilation.
    joins = []
    for alias, join in query.alias_map.items():
        if type(join) is BaseTable and alias == query.model._meta.db_table:
            continue
        if (
            type(join) is not Join
            or not _SQL_HOOKS.isdisjoint(vars(join))
            or join.filtered_relation is not None
            or alias != join.table_alias
        ):
            return None
        relation = _relation(join.join_field, join)
        if relation is None:
            return None
        joins.append(
            (
                alias,
                join.parent_alias,
                join.table_name,
                join.join_type,
                join.nullable,
                bool(query.alias_refcount[alias]),
                relation,
            )
        )
    return tuple(joins)


def _related(opts: Any, requested: Any, depth: int, path: tuple, result: list) -> bool:
    """Record joins Django adds only when compiling select_related()."""
    if requested is True:
        if depth <= 0:
            return True
        fields = ((f.name, f, True) for f in opts.fields if select_related_descend(f, False, None, {}))
    elif type(requested) is dict:
        fields = ((name, opts.get_field(name), child) for name, child in requested.items())
    else:
        return False
    for name, field, child in fields:
        if field.name != name:
            return False
        relation = _relation(field)
        if relation is None or len(result) >= 16:
            return False
        key = (*path, field.name)
        result.append((key, relation))
        if child and not _related(field.related_model._meta, child, depth - 1, key, result):
            return False
    return True


def _owner(query: Query, alias: str) -> type | None:
    if alias == query.model._meta.db_table:
        return query.model
    join = query.alias_map.get(alias)
    return join.join_field.related_model if type(join) is Join else None


def _shape(compiler: SQLCompiler, *, skip_annotations: bool = False) -> tuple | None:
    """Return a stable SELECT shape or defer to Django's full compiler.

    Predicates are compiled afresh. Joins must have no variable ON
    expressions. An annotation caller must validate its own grouping.
    """
    query = compiler.query
    if (
        type(query) is not Query
        or query.model is None
        or not query.alias_cols
        or query.combinator
        or (not skip_annotations and (query.annotations or query.group_by is not None))
        or query.distinct
        or query.extra
        or query.extra_tables
        or query.extra_order_by
        or query.deferred_loading[0]
        or query.select_for_update
        or query.explain_info
        or query.subquery
        or query.external_aliases
        or query._filtered_relations
        or type(query.where) is not WhereNode
        or len(query.alias_map) > 17
    ):
        return None
    opts = query.model._meta
    table = opts.db_table
    columns = _columns(opts)
    if columns is None or not _SQL[BaseTable].unchanged():
        return None
    if query.alias_map:
        base = query.alias_map.get(table)
        if (
            type(base) is not BaseTable
            or not _SQL_HOOKS.isdisjoint(vars(base))
            or base.table_name != table
            or base.table_alias != table
        ):
            return None
    joins = _joins(query) if len(query.alias_map) > 1 else ()
    if joins is None:
        return None
    lookups = []
    for lookup in query.where.children:
        if (
            type(lookup).__module__ not in ("django.db.models.lookups", "django.db.models.fields.related_lookups")
            or type(lookup.lhs) is not Col
            or not lookup.rhs_is_direct_value()
            or lookup.lhs.target is not lookup.lhs.output_field
            or lookup.contains_aggregate
            or lookup.contains_over_clause
        ):
            return None
        lookups.append(type(lookup))
        owner = _owner(query, lookup.lhs.alias)
        if owner is None or getattr(lookup.lhs.target, "model", None) is not owner:
            return None
    order = query.order_by or (opts.ordering if query.default_ordering else ()) or ()
    if type(order) not in (tuple, list):
        return None
    related = []
    try:
        if query.select_related and not _related(opts, query.select_related, query.max_depth, (), related):
            return None
        for name in order:
            if type(name) is not str:
                return None
            field_name = name.removeprefix("-")
            current = opts
            if "__" in field_name:
                *path, field_name = field_name.split("__")
                for part in path:
                    field = current.get_field(part)
                    relation = _relation(field)
                    if relation is None:
                        return None
                    related.append((name, relation))
                    current = field.related_model._meta
            field = current.pk if field_name == "pk" else current._forward_fields_map.get(field_name)
            if field is None or field.is_relation or not field.concrete:
                return None
    except FieldDoesNotExist:
        return None
    # The template contains the ON clause. Recheck the current wrapper
    # before reusing it or caching SQL produced by an application hook.
    if (joins or related) and (
        not _orm_relations._CHECKS.unchanged()
        or _orm_postgres.integer_adapters(compiler.connection, ()) is None
        or not _orm_postgres.supports_joins(compiler.connection)
    ):
        return None
    if skip_annotations or (query.default_cols and query.selected is None and not query.select):
        projection = None
    elif query.selected and not query.default_cols and len(query.selected) == len(query.select):
        projection = tuple(query.selected.items())
        for index, ((name, position), col) in enumerate(zip(projection, query.select, strict=True)):
            if (
                type(position) is not int
                or position != index
                or type(col) is not Col
                or col.output_field is not col.target
            ):
                return None
            if col.alias == table:
                if col.target is not (opts.pk if name == "pk" else opts._forward_fields_map.get(name)):
                    return None
            elif _owner(query, col.alias) is not col.target.model or not col.target.concrete:
                return None
        if joins:
            projection = tuple(
                (name, col.alias, col.target) for (name, _), col in zip(projection, query.select, strict=True)
            )
    else:
        return None
    return (
        query.model,
        table,
        columns,
        projection,
        tuple(order),
        query.standard_ordering,
        query.low_mark,
        query.high_mark,
        joins,
        tuple(related),
        tuple(lookups),
    )


def _standard(compiler: SQLCompiler) -> bool:
    return (
        type(compiler) is SQLCompiler
        and type(compiler).as_sql is _AS_SQL
        and compiler.elide_empty
        and "compile" not in vars(compiler)
        and "as_sql" not in vars(compiler)
    )


def _with_predicate(compiler: SQLCompiler, predicate: tuple) -> tuple[str, Any]:
    """Django generates the full statement using the already compiled WHERE."""
    where = compiler.query.where
    if not where:
        return compiler.as_sql()
    compile_node = compiler.compile
    compiler.compile = lambda node: predicate if node is where else compile_node(node)
    try:
        return compiler.as_sql()
    finally:
        del compiler.compile


def _parts(sql: str, where: str) -> tuple[str, str] | None:
    """Retain the SQL around a single, unambiguous Django WHERE clause.

    Django compiles the entire predicate again on each hit. Changes in
    parameter count, operators, and grouping then need no new SELECT.
    """
    if len(sql) > 4096:
        return None
    if not where:
        return sql, ""
    clause = " WHERE " + where
    prefix, matched, suffix = sql.partition(clause)
    if matched and clause not in suffix:
        return prefix + " WHERE ", suffix
    return None


class SelectCache:
    """One LRU per worker and database alias. Never retain a query or its parameters."""

    def __init__(self) -> None:
        self.entries: OrderedDict[tuple, tuple] = OrderedDict()

    def _put(self, key: tuple, entry: tuple) -> None:
        self.entries[key] = entry
        if len(self.entries) > _LIMIT:
            self.entries.popitem(last=False)

    def scalar(self, compiler: SQLCompiler, *, exists: bool, build: Callable[[], SQLCompiler]) -> tuple | None:
        """Reuse only the SQL of an unsliced count() or exists().

        Django builds the first statement. Its only possible parameter
        outside WHERE is the constant selected by Query.exists().
        """
        query = compiler.query
        if query.is_sliced or not _standard(compiler):
            return None
        shape = _shape(compiler)
        if shape is None:
            return None
        try:
            predicate = compiler.compile(query.where) if query.where else ("", ())
        except FullResultSet:
            return None
        key = shape, exists
        entry = self.entries.get(key)
        if entry is not None:
            self.entries.move_to_end(key)
            prefix, suffix, constants, expression = entry
            sql = prefix + predicate[0] + suffix
            return sql, constants + tuple(predicate[1]), expression

        built = build()
        sql, params = _with_predicate(built, predicate)
        # Keep Django's generated SELECT constant or COUNT(*) expression,
        # never the values supplied by the caller in the WHERE clause.
        expression, (_, bound), _ = built.select[0]
        if (
            (parts := _parts(sql, predicate[0])) is not None
            and not built.has_extra_select
            and len(built.select) == 1
            and (len(built.query.alias_map) == 1 or _joins(built.query) is not None)
            and len(params) == len(predicate[1]) + len(bound)
            and (not bound or (exists and tuple(bound) == (1,)))
        ):
            self._put(key, (*parts, tuple(bound), expression))
        return sql, params, expression

    def compile(self, compiler: SQLCompiler) -> tuple[str, Any]:
        if not _standard(compiler):
            return compiler.as_sql()
        query = compiler.query
        if query.annotations:
            from ._orm_aggregates import compile_annotations  # noqa: PLC0415

            return compile_annotations(self, compiler)
        key = _shape(compiler)
        if key is None:
            return compiler.as_sql()
        where = query.where
        try:
            predicate = compiler.compile(where) if where else ("", ())
        except FullResultSet:
            return compiler.as_sql()
        entry = self.entries.get(key)
        if entry is not None:
            self.entries.move_to_end(key)
            prefix, suffix, compiler.select, compiler.klass_info, compiler.annotation_col_map = entry
            sql = prefix + predicate[0] + suffix
            compiler.col_count = len(compiler.select)
            compiler.has_extra_select = False
            return sql, tuple(predicate[1])

        sql, params = _with_predicate(compiler, predicate)
        if (
            (parts := _parts(sql, predicate[0])) is not None
            and not compiler.has_extra_select
            and (len(query.alias_map) == 1 or _joins(query) is not None)
            and len(params) == len(predicate[1])
            and all(type(col) is Col and not bound for col, (_, bound), _ in compiler.select)
        ):
            self._put(key, (*parts, compiler.select, compiler.klass_info, compiler.annotation_col_map))
        return sql, params
